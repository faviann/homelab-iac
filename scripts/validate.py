"""Deterministic, non-live repository validation: the program behind ./validate.sh.

It runs on the system Python with the standard library only, because it checks
its grammar and the uv prerequisite before it may use uv.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, NoReturn, Sequence


REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS = REPO_ROOT / "tests"
LAUNCHER_TESTS = "tests/regression/test_lifecycle_launchers.py"
LAUNCHERS = sorted(path.name for path in (TESTS / "regression").glob("*_launcher.py"))
FAST_LAUNCHERS = (
    "lxc_lifecycle_decision_launcher.py",
    "lxc_lifecycle_planning_barrier_launcher.py",
)

# pytest's status when it selected no test.
NO_TESTS = 5

# Not derived from CPU count: many tests start playbooks of their own, and some
# give a command only a few seconds.
PYTEST_WORKERS = 6

USAGE = """\
Usage: ./validate.sh [operation] [options]

With no operation, run the comprehensive non-live handoff validation:
repo-wide lint, the full lifecycle regression set, and the whole test suite.
A lint failure stops the rest. Otherwise every result is reported.

Operations:
  lint                        Run repo-wide production-profile lint only
  lifecycle [--full] [--only <launcher.py>]... [--fail-fast]
                              Run the lifecycle regression set
  tests [<target>...]         Run the test suite, optionally restricted to
                              targets inside tests/ (a path, optionally with a
                              ::node-id suffix)

Options:
  --full                      Run the full lifecycle regression set
  --only <launcher.py>        Run only this lifecycle launcher (repeatable)
  --fail-fast                 Stop the lifecycle set after the first failure
  --help                      Show this help
"""


class Parser(argparse.ArgumentParser):
    def __init__(self, **options: object) -> None:
        super().__init__(allow_abbrev=False, **options)

    def format_help(self) -> str:
        return USAGE

    def error(self, message: str) -> NoReturn:
        self.exit(2, f"validate.sh: {message}\nTry './validate.sh --help' for usage.\n")


def parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = Parser()
    operations = parser.add_subparsers(dest="operation", metavar="operation")
    operations.add_parser("lint")
    lifecycle = operations.add_parser("lifecycle")
    selection = lifecycle.add_mutually_exclusive_group()
    selection.add_argument("--full", action="store_true")
    selection.add_argument("--only", action="append", choices=LAUNCHERS)
    lifecycle.add_argument("--fail-fast", action="store_true")
    operations.add_parser("tests").add_argument("targets", nargs="*")
    options = parser.parse_args(argv)
    for target in getattr(options, "targets", ()):
        if not (REPO_ROOT / target.partition("::")[0]).resolve().is_relative_to(TESTS):
            parser.error(f"test target outside tests/: {target}")
    return options


@dataclass(frozen=True)
class Step:
    name: str
    argv: Sequence[str]
    passing: frozenset[int] = frozenset({0})
    # Failures after which later stages still run.
    tolerated: frozenset[int] = frozenset()


# Steps in one stage run together. Stages run in order.
Stage = Sequence[Step]


def uv_run(*argv: str) -> list[str]:
    return ["uv", "run", "--locked", *argv]


COLLECTIONS = Step(
    "collections",
    uv_run("python", "-m", "scripts.live_dependencies", "--declared-collections"),
)
LINT = Step("lint", uv_run("ansible-lint"))


def pytest_steps(*arguments: str, fail_fast: bool = False) -> tuple[Step, Step]:
    """The tests that may overlap, and the ones that must run alone."""
    passing = frozenset({0, NO_TESTS})
    # pytest exits 1 for failed tests.
    tolerated = frozenset() if fail_fast else frozenset({1})
    if fail_fast:
        arguments = ("--exitfirst", *arguments)
    parallel = ("-n", str(PYTEST_WORKERS), "--dist=worksteal", "--max-worker-restart=0")
    return (
        Step(
            "parallel tests",
            uv_run("pytest", *parallel, "-m", "not serial", *arguments),
            passing,
            tolerated,
        ),
        Step(
            "serial tests",
            uv_run("pytest", "-n", "0", "-m", "serial", *arguments),
            passing,
            tolerated,
        ),
    )


def plan(options: argparse.Namespace) -> list[Stage]:
    if options.operation is None:
        parallel, serial = pytest_steps()
        return [[COLLECTIONS], [LINT, parallel], [serial]]
    if options.operation == "lint":
        return [[COLLECTIONS], [LINT]]
    if options.operation == "tests":
        # Each lifecycle launcher has its own operation, so the suite leaves
        # them out unless a target names their file.
        parallel, serial = pytest_steps(f"--ignore={LAUNCHER_TESTS}", *options.targets)
        return [[COLLECTIONS], [serial], [parallel]]
    launchers = LAUNCHERS if options.full else options.only or FAST_LAUNCHERS
    parallel, serial = pytest_steps(
        "--verbose",
        "--durations=0",
        *(f"{LAUNCHER_TESTS}::test_launcher[{name}]" for name in launchers),
        fail_fast=options.fail_fast,
    )
    return [[serial], [parallel]]


# A closed terminal stops the run too, unless nohup asked to outlive it.
STOP_SIGNALS = {signal.SIGINT, signal.SIGTERM} | (
    {signal.SIGHUP} if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN else set()
)
EVENTS = STOP_SIGNALS | {signal.SIGCHLD}


def run_stage(stage: Stage, environment: Mapping[str, str], scratch: Path) -> dict[str, int]:
    """Run the steps together, each in its own process group, until all have ended.

    The caller blocks EVENTS, so a signal waits for sigwait and can never land
    between starting a step and recording it. A group is signalled only while
    its leader is unreaped, so its ID cannot belong to anyone else.
    """
    together = len(stage) > 1
    running: dict[int, Step] = {}
    statuses: dict[str, int] = {}
    stopping = False

    def stop(signal_number: int) -> None:
        nonlocal stopping
        stopping = True
        for pid in running:
            os.killpg(pid, signal_number)

    for step in stage:
        log = scratch / f"{step.name}.log"
        running[
            os.posix_spawnp(
                step.argv[0],
                step.argv,
                {**environment, "ANSIBLE_CACHE_PLUGIN_CONNECTION": f"{scratch}/{step.name}-cache"},
                file_actions=[
                    (os.POSIX_SPAWN_OPEN, 1, log, os.O_WRONLY | os.O_CREAT, 0o600),
                    (os.POSIX_SPAWN_DUP2, 1, 2),
                ] if together else (),
                setsid=True,
                setsigmask=(),
                setsigdef=(signal.SIGINT, signal.SIGQUIT, signal.SIGPIPE, signal.SIGXFSZ),
            )
        ] = step

    interrupted_by = None
    while running:
        event = signal.sigwait(EVENTS)
        if event in STOP_SIGNALS:
            interrupted_by = event
            stop(event)
            continue
        for pid in list(running):
            if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                continue
            os.killpg(pid, signal.SIGKILL)  # whatever the step left behind
            status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
            status = 128 - status if status < 0 else status
            step = running.pop(pid)
            if not stopping:
                statuses[step.name] = status
            if step is LINT and status:
                stop(signal.SIGTERM)
    if interrupted_by:
        raise SystemExit(128 + interrupted_by)
    return statuses


def report(step: Step, status: int, scratch: Path) -> None:
    result = f"failed (exit {status})" if status else "passed"
    stream = sys.stderr if status else sys.stdout
    output = (scratch / f"{step.name}.log").read_text(encoding="utf-8", errors="replace")
    print(f"validate.sh: {step.name} {result}\n{output}", file=stream, flush=True)


def run(stages: Sequence[Stage], environment: Mapping[str, str], scratch: Path) -> int:
    statuses: dict[str, int] = {}
    failed: list[str] = []
    for stage in stages:
        statuses |= run_stage(stage, environment, scratch)
        go_on = True
        for step in stage:
            status = statuses.get(step.name)  # None when it was stopped
            if status is None:
                continue
            if len(stage) > 1:
                report(step, status, scratch)
            if status not in step.passing:
                failed.append(step.name)
                go_on = go_on and status in step.tolerated
        if not go_on:
            break
    if failed:
        print(f"validate.sh: failed: {', '.join(failed)}", file=sys.stderr)
        return statuses[failed[0]]
    # One of the two test steps may select nothing, but not both.
    return NO_TESTS if list(statuses.values()).count(NO_TESTS) == 2 else 0


def main() -> int:
    options = parse(sys.argv[1:])
    os.chdir(REPO_ROOT)
    require_uv = 'source scripts/lib/uv-prerequisite.sh && require_uv'
    if subprocess.run(["/bin/bash", "-c", require_uv, "validate.sh"]).returncode:
        return 1
    signal.pthread_sigmask(signal.SIG_BLOCK, EVENTS)
    # Every step, and everything it starts, gets the repository's fixtures and a
    # throwaway fact cache instead of the operator's (ADR-0008).
    environment = {
        **os.environ,
        "ANSIBLE_INVENTORY": str(TESTS / "fixtures/ansible/inventory.yml"),
        "ANSIBLE_VAULT_PASSWORD_FILE": str(TESTS / "fixtures/ansible/vault-pass"),
    }
    environment.pop("PYTEST_ADDOPTS", None)
    with tempfile.TemporaryDirectory(prefix="homelab-validate-") as scratch:
        status = run(plan(options), environment, Path(scratch))
    # pytest exits 2 instead of 1 when --exitfirst stops its workers.
    return 1 if status and options.operation == "lifecycle" else status


if __name__ == "__main__":
    raise SystemExit(main())
