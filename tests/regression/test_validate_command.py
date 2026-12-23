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
TIMING_SENSITIVE = {RUN_LOCK, "proxmox_lxc_host_config_readiness_deadline_launcher.py"}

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
    step = "parallel" if "not serial" in argv else "serial"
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


def test_handoff_overlaps_lint_with_the_tests_and_then_runs_serial_tests_alone(
    validate: Validate,
) -> None:
    # Lint and the parallel tests each wait for the other, so a run that did
    # not overlap them would never finish.
    result = validate.run(
        lint="touch lint; until [ -e parallel ]; do sleep .02; done; echo from-lint; touch lint-done",
        parallel="touch parallel; until [ -e lint ]; do sleep .02; done; echo from-parallel; touch parallel-done",
        serial="[ -e lint-done ] && [ -e parallel-done ] && echo from-serial",
    )

    assert result.returncode == 0, result.stderr
    assert validate.steps[0] == "collections"
    assert sorted(validate.steps[1:3]) == ["lint", "parallel"]
    assert validate.steps[3:] == ["serial"]
    for step in ("lint", "parallel", "serial"):
        assert f"from-{step}" in result.stdout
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


@pytest.mark.parametrize(
    ("parallel", "serial", "expected"),
    [(1, 0, 1), (0, 1, 1), (5, 0, 0), (0, 5, 0), (5, 1, 1), (5, 5, 5)],
)
def test_both_test_steps_run_and_a_failure_in_either_fails_the_run(
    validate: Validate, parallel: int, serial: int, expected: int
) -> None:
    result = validate.run(
        parallel=f"echo from-parallel; exit {parallel}", serial=f"echo from-serial; exit {serial}"
    )

    assert result.returncode == expected
    assert "from-parallel" in result.stdout + result.stderr
    assert "from-serial" in result.stdout
    failed = [f"{name} tests" for name, status in (("parallel", parallel), ("serial", serial)) if status == 1]
    if failed:
        assert result.stderr.endswith(f"validate.sh: failed: {', '.join(failed)}\n")


@pytest.mark.parametrize("status", ["exit 3", "exit 4", "kill -KILL $$"])
def test_a_pytest_run_that_broke_ends_the_run_with_its_status(
    validate: Validate, status: str
) -> None:
    result = validate.run("tests", serial=status)

    assert result.returncode == (137 if "kill" in status else int(status[-1]))
    assert validate.steps == ["collections", "serial"]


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
        lint="until [ -e parallel ]; do sleep .02; done; echo from-lint; exit 41",
        parallel=STUBBORN.format("parallel"),
    )

    assert result.returncode == 41
    assert "from-lint" in result.stderr
    assert "serial" not in validate.steps
    assert_gone(validate, "parallel")


@pytest.mark.parametrize("operation", [(), ("tests",)])
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_an_interrupted_run_leaves_no_process_behind(
    validate: Validate, operation: tuple[str, ...], number: signal.Signals
) -> None:
    steps = ("serial",) if operation else ("lint", "parallel")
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

    assert validate.steps == ["collections", "serial", "parallel"]
    for call in validate.calls[1:]:
        assert call["argv"][-1 - len(target) :] == [f"--ignore={LAUNCHER_TESTS}", *target]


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

    assert validate.steps == ["serial", "parallel"]
    node_ids = [f"{LAUNCHER_TESTS}::test_launcher[{name}]" for name in selected]
    for call in validate.calls:
        assert call["argv"][-len(selected) :] == node_ids
        assert "--exitfirst" not in call["argv"]
    # Real pytest finds a test behind every node ID, and only the serial step,
    # which has no workers, gets the launchers that discriminate on time.
    serial, parallel = (call["argv"][3:] for call in validate.calls)
    assert serial[:2] == ["-n", "0"]
    assert collected(serial) == {name for name in selected if name in TIMING_SENSITIVE}
    assert collected(parallel) == {name for name in selected if name not in TIMING_SENSITIVE}


def collected(arguments: list[str]) -> set[str]:
    listing = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-qq", *arguments],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert listing.returncode in (0, 5), listing.stdout + listing.stderr
    return set(re.findall(r"^\S+::test_launcher\[(.+)\]$", listing.stdout, re.MULTILINE))


@pytest.mark.parametrize(
    ("failing", "status", "steps"),
    [("serial", 1, ["serial"]), ("parallel", 2, ["serial", "parallel"])],
)
def test_fail_fast_stops_after_the_first_failure(
    validate: Validate, failing: str, status: int, steps: list[str]
) -> None:
    # pytest itself exits 2 when --exitfirst stops its parallel workers.
    result = validate.run("lifecycle", "--full", "--fail-fast", **{failing: f"exit {status}"})

    assert result.returncode == 1
    assert validate.steps == steps
    assert all("--exitfirst" in call["argv"] for call in validate.calls)
