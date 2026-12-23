"""Contract of ./validate.sh, driven through a stand-in uv."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests/fixtures/ansible"
LAUNCHER_TESTS = "tests/regression/test_lifecycle_launchers.py"
DECISION = "lxc_lifecycle_decision_launcher.py"
BARRIER = "lxc_lifecycle_planning_barrier_launcher.py"
RUN_LOCK = "lifecycle_run_lock_launcher.py"

# Seconds before a stuck run fails its test. A healthy one takes under one.
DEADLINE = 20

# Records the call, then runs the shell snippet the test chose for this step.
FAKE_UV = f"""#!{sys.executable}
import json, os, sys
cwd = os.getcwd()
os.chdir(os.environ["FAKE_UV_STATE"])
argv = sys.argv[1:]
if "scripts.live_dependencies" in argv:
    step = "collections"
elif "ansible-lint" in argv:
    step = "lint"
else:
    step = "targets" if "--collect-only" in argv else "tests"
with open("calls", "a") as calls:
    calls.write(json.dumps({{
        "step": step,
        "argv": argv,
        "cwd": cwd,
        "inventory": os.environ.get("ANSIBLE_INVENTORY"),
        "vault": os.environ.get("ANSIBLE_VAULT_PASSWORD_FILE"),
        "cache": os.environ.get("ANSIBLE_CACHE_PLUGIN_CONNECTION"),
        "addopts": os.environ.get("PYTEST_ADDOPTS"),
    }}) + "\\n")
os.execv("/bin/bash", ["bash", "-c", os.environ.get("FAKE_" + step.upper(), "")])
"""


def background_job_signals() -> None:
    """A background job starts with SIGINT ignored. SIGHUP is ignored only under nohup."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_DFL)


class Validate:
    """One stand-in run: its state directory, the calls it made, and its result."""

    def __init__(self, tmp_path: Path) -> None:
        self.state = tmp_path
        (tmp_path / "bin").mkdir()
        uv = tmp_path / "bin/uv"
        uv.write_text(FAKE_UV, encoding="utf-8")
        uv.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
            "FAKE_UV_STATE": str(tmp_path),
            "TMPDIR": str(tmp_path),
            # Operator values that no step may see.
            "ANSIBLE_INVENTORY": "/operator/inventory",
            "ANSIBLE_VAULT_PASSWORD_FILE": "/operator/vault-pass",
            "ANSIBLE_CACHE_PLUGIN_CONNECTION": "/operator/cache",
            "PYTEST_ADDOPTS": "--operator-option",
        }

    @contextmanager
    def start(self, *arguments: str, **steps: str) -> Iterator[subprocess.Popen[str]]:
        snippets = {f"FAKE_{step.upper()}": snippet for step, snippet in steps.items()}
        with subprocess.Popen(
            [str(REPO_ROOT / "validate.sh"), *arguments],
            cwd=self.state,
            env={**self.env, **snippets},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=background_job_signals,
        ) as process:
            try:
                yield process
            finally:
                # Ask first, so that a stuck run still stops its steps.
                process.terminate()
                try:
                    process.wait(timeout=DEADLINE)
                except subprocess.TimeoutExpired:
                    process.kill()

    def run(self, *arguments: str, **steps: str) -> subprocess.CompletedProcess[str]:
        with self.start(*arguments, **steps) as process:
            stdout, stderr = process.communicate(timeout=DEADLINE)
        return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)

    @property
    def calls(self) -> list[dict[str, object]]:
        calls = self.state / "calls"
        return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    @property
    def steps(self) -> list[str]:
        return [call["step"] for call in self.calls]


@pytest.fixture
def validate(tmp_path: Path) -> Validate:
    return Validate(tmp_path)


def wait_for(*paths: Path) -> None:
    deadline = time.monotonic() + DEADLINE
    while not all(path.exists() for path in paths):
        assert time.monotonic() < deadline, f"never appeared: {paths}"
        time.sleep(0.02)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_handoff_overlaps_lint_with_the_tests(validate: Validate) -> None:
    # Lint and the tests each wait for the other, so a run that did
    # not overlap them would never finish.
    result = validate.run(
        lint="touch lint; until [ -e tests ]; do sleep .02; done; echo from-lint",
        tests="touch tests; until [ -e lint ]; do sleep .02; done; echo from-tests",
    )

    assert result.returncode == 0, result.stderr
    assert validate.steps[0] == "collections"
    assert sorted(validate.steps[1:]) == ["lint", "tests"]
    assert "from-lint" in result.stdout and "from-tests" in result.stdout
    # Lifecycle launchers are part of the handoff.
    assert not any("--ignore" in argument for call in validate.calls for argument in call["argv"])


@pytest.mark.parametrize("operation", [(), ("lint",), ("lifecycle",), ("tests",)])
def test_every_step_gets_fixtures_and_a_private_temporary_cache(
    validate: Validate, operation: tuple[str, ...]
) -> None:
    result = validate.run(*operation)

    assert result.returncode == 0, result.stderr
    assert validate.calls
    for call in validate.calls:
        assert call["argv"][:2] == ["run", "--locked"]
        assert call["cwd"] == str(REPO_ROOT)
        assert call["inventory"] == str(FIXTURES / "inventory.yml")
        assert call["vault"] == str(FIXTURES / "vault-pass")
        assert call["addopts"] is None
        assert Path(call["cache"]).is_relative_to(validate.state)
    assert len({call["cache"] for call in validate.calls}) == len(validate.calls)
    # The run's scratch directory is gone.
    assert sorted(path.name for path in validate.state.iterdir()) == ["bin", "calls"]


@pytest.mark.parametrize("operation", [(), ("tests",)])
@pytest.mark.parametrize("status", ["exit 1", "exit 4", "exit 5", "kill -KILL $$"])
def test_a_pytest_failure_fails_the_run_with_its_status(
    validate: Validate, operation: tuple[str, ...], status: str
) -> None:
    result = validate.run(*operation, tests=f"echo from-tests; {status}")

    assert result.returncode == (137 if "kill" in status else int(status[-1]))
    assert "from-tests" in result.stdout + result.stderr
    assert result.stderr.endswith("validate.sh: failed: tests\n")


def test_a_failed_collection_install_stops_before_any_gate(validate: Validate) -> None:
    assert validate.run(collections="exit 1").returncode == 1
    assert validate.steps == ["collections"]


@pytest.mark.parametrize("operation", [(), ("lint",)])
def test_every_lint_failure_fails_the_run(validate: Validate, operation: tuple[str, ...]) -> None:
    # 5 means "no tests" from pytest, but is a failure from ansible-lint.
    result = validate.run(*operation, lint="exit 5")

    assert result.returncode == 5
    assert result.stderr.endswith("validate.sh: failed: lint\n")


# Builtins only: bash drops a SIGINT that lands while it waits for a command.
STUBBORN = (
    "(trap '' HUP INT TERM; exec sleep 300) & "
    "echo $! >{0}-child; echo $$ >{0}-leader; : >{0}; exec sleep 300"
)


def test_a_lint_failure_stops_the_tests(validate: Validate) -> None:
    result = validate.run(
        lint="until [ -e tests ]; do sleep .02; done; echo from-lint; exit 41",
        tests=STUBBORN.format("tests"),
    )

    assert result.returncode == 41
    assert "from-lint" in result.stderr
    assert_gone(validate, "tests")


@pytest.mark.parametrize("operation", [(), ("tests",)])
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_an_interrupted_run_leaves_no_process_behind(
    validate: Validate, operation: tuple[str, ...], number: signal.Signals
) -> None:
    steps = ("tests",) if operation else ("lint", "tests")
    with validate.start(*operation, **{step: STUBBORN.format(step) for step in steps}) as process:
        wait_for(*(validate.state / step for step in steps))
        process.send_signal(number)
        assert process.wait(timeout=DEADLINE) == 128 + number

    assert_gone(validate, *steps)
    assert not list(validate.state.glob("homelab-validate-*"))


def assert_gone(validate: Validate, *steps: str) -> None:
    pids = [int((validate.state / f"{step}{part}").read_text()) for step in steps for part in ("-child", "-leader")]
    # A killed orphan stays visible until init reaps it.
    deadline = time.monotonic() + DEADLINE
    while any(map(alive, pids)) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not [pid for pid in pids if alive(pid)]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("bogus",), "invalid choice"),
        (("--bogus",), "unrecognized arguments"),
        (("lint", "--bogus"), "unrecognized arguments"),
        (("lint", "playbooks"), "unrecognized arguments"),
        (("lint", "--bogus:--help"), "unrecognized arguments"),
        (("lifecycle", "--ful"), "unrecognized arguments"),
        (("lifecycle", "--only"), "expected one argument"),
        (("lifecycle", "--only", "missing.py"), DECISION),
        (("lifecycle", "--full", "--only", DECISION), "not allowed with"),
        (("tests", "--bogus"), "unrecognized arguments"),
        (("tests", "validate.sh"), "test target outside tests/"),
        (("tests", "../outside/test_x.py"), "test target outside tests/"),
        (("tests", "tests/../validate.sh"), "test target outside tests/"),
        (("tests", ""), "test target outside tests/"),
        (("tests", "::test_foo"), "test target outside tests/"),
    ],
)
def test_invalid_usage_exits_2_before_any_work(
    validate: Validate, arguments: tuple[str, ...], message: str
) -> None:
    result = validate.run(*arguments)

    assert result.returncode == 2
    assert result.stderr.startswith("validate.sh: ")
    assert message in result.stderr
    assert "--help" in result.stderr
    assert validate.calls == []


@pytest.mark.parametrize("operation", [(), ("lint",), ("lifecycle",), ("tests",)])
def test_help_names_every_operation(validate: Validate, operation: tuple[str, ...]) -> None:
    result = validate.run(*operation, "--help")

    assert result.returncode == 0
    for name in ("lint", "lifecycle", "tests"):
        assert f"  {name} " in result.stdout
    assert validate.calls == []


def test_lint_runs_repo_wide(validate: Validate) -> None:
    validate.run("lint")

    assert validate.steps == ["collections", "lint"]
    assert validate.calls[1]["argv"][-1] == "ansible-lint"


@pytest.mark.parametrize("target", [(), ("tests/unit/test_x.py::test_y[a::b]", "tests/regression")])
def test_tests_forwards_its_targets_and_leaves_the_launchers_out(
    validate: Validate, target: tuple[str, ...]
) -> None:
    validate.run("tests", *target)

    assert validate.steps == ["collections", *(["targets"] if target else []), "tests"]
    assert validate.calls[-1]["argv"][-1 - len(target) :] == [f"--ignore={LAUNCHER_TESTS}", *target]


@pytest.mark.parametrize(
    "target", ["tests/unit/test_missing.py", "tests/regression/test_validate_command.py::test_missing"]
)
def test_a_target_pytest_cannot_find_exits_4_and_is_named(validate: Validate, target: str) -> None:
    # The real pytest, because the fake one cannot lose the error as workers do.
    result = validate.run(
        "tests", target, targets=f"exec {sys.executable} -m pytest --collect-only -qq {REPO_ROOT / target}"
    )

    assert result.returncode == 4
    assert target in result.stdout + result.stderr
    assert "tests" not in validate.steps


@pytest.mark.parametrize(
    ("arguments", "selected"),
    [
        ((), [DECISION, BARRIER]),
        (("--only", RUN_LOCK, "--only", DECISION), [RUN_LOCK, DECISION]),
        (("--full",), sorted(path.name for path in (REPO_ROOT / "tests/regression").glob("*_launcher.py"))),
    ],
)
def test_lifecycle_selects_launchers(
    validate: Validate, arguments: tuple[str, ...], selected: list[str]
) -> None:
    validate.run("lifecycle", *arguments)

    assert validate.steps == ["tests"]
    node_ids = [f"{LAUNCHER_TESTS}::test_launcher[{name}]" for name in selected]
    arguments = validate.calls[0]["argv"][3:]
    assert arguments[-len(selected) :] == node_ids
    assert "--exitfirst" not in arguments
    # Real pytest finds a test behind every node ID.
    assert collected(arguments) == set(selected)


def collected(arguments: list[str]) -> set[str]:
    listing = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-qq", *arguments],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert listing.returncode == 0, listing.stdout + listing.stderr
    return set(re.findall(r"^\S+::test_launcher\[(.+)\]$", listing.stdout, re.MULTILINE))


def test_fail_fast_reaches_pytest_and_a_stopped_run_fails(validate: Validate) -> None:
    # pytest itself exits 2 when --exitfirst stops its workers.
    result = validate.run("lifecycle", "--full", "--fail-fast", tests="exit 2")

    assert result.returncode == 1
    assert "--exitfirst" in validate.calls[0]["argv"]
