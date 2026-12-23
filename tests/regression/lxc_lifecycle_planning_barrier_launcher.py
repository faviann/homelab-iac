#!/usr/bin/env python3
"""Thin runner for the targeted LXC lifecycle planning barrier fixture."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests" / "regression" / "fixtures"
ASSETS = FIXTURES / "lxc_lifecycle_facade_assets"
INVENTORY = FIXTURES / "lxc_lifecycle_planning_barrier_inventory.yml"
PLAYBOOK = FIXTURES / "lxc_lifecycle_planning_barrier_test.yml"
ANSIBLE_PLAYBOOK = ansible_playbook_command(supplies_own_inventory=True)
INITIAL_STATES = {
    7101: "stopped",
    7102: "absent",
    7103: "absent",
    7104: "absent",
    7105: "stopped",
    7106: "running",
}
CASES: dict[str, tuple[str, ...]] = {
    "blocked": ("--limit", "barrier_valid,barrier_invalid,barrier_compile_invalid"),
    "check": ("--limit", "barrier_valid,barrier_absent,barrier_running", "--check"),
    "execution_failure": (
        "--limit",
        "barrier_valid,barrier_absent",
        "-e",
        "lifecycle_test_execution_failure_host=barrier_valid",
    ),
    "self_skip": ("--limit", "workstation"),
    "self_include": ("--limit", "workstation", "-e", "proxmox_skip_self=false"),
}
# Check mode writes no events, so its output is the only record of which guests
# it configured.
CHECK_OUTPUT = (
    "Check mode skips guest configuration for container 7101",
    "Check mode skips guest configuration for container 7103",
    "Base system configured by facade test double",
)


def run_case(temp_root: Path, name: str) -> bool:
    state_dir = temp_root / name
    state_dir.mkdir()
    for vmid, state in INITIAL_STATES.items():
        (state_dir / f"{vmid}.state").write_text(state, encoding="utf-8")
        (state_dir / f"{vmid}.events").write_text("", encoding="utf-8")
    env = os.environ.copy()
    env["PATH"] = f"{ASSETS / 'bin'}:{env['PATH']}"
    env["LIFECYCLE_TEST_STATE_DIR"] = str(state_dir)
    env["ANSIBLE_ROLES_PATH"] = os.pathsep.join(
        [str(ASSETS / "roles"), str(REPO_ROOT / "playbooks" / "roles")]
    )
    env["ANSIBLE_COLLECTIONS_PATH"] = os.pathsep.join(
        [str(ASSETS / "collections"), str(REPO_ROOT / "collections")]
    )
    proc = subprocess.run(
        [
            *ANSIBLE_PLAYBOOK,
            "-i",
            str(INVENTORY),
            str(PLAYBOOK),
            "-e",
            f"lifecycle_test_state_dir={state_dir}",
            "-e",
            f"lifecycle_test_case={name}",
            *CASES[name],
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=env,
    )
    expected_output = [
        f"lifecycle_case_assertions_complete={name}",
        *(CHECK_OUTPUT if name == "check" else ()),
    ]
    missing = [line for line in expected_output if line not in proc.stdout]
    if proc.returncode != 0 or missing:
        print(f"lifecycle planning barrier case {name!r} failed; missing {missing}", file=sys.stderr)
        print(f"{proc.stdout}\n{proc.stderr}", file=sys.stderr)
        return False
    return True


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="lxc-planning-barrier-") as temp_dir:
        temp_root = Path(temp_dir)
        # Every case owns an isolated state directory and ansible-playbook
        # process, so the case matrix runs concurrently for fast feedback.
        with ThreadPoolExecutor(max_workers=len(CASES)) as executor:
            if not all(list(executor.map(lambda name: run_case(temp_root, name), CASES))):
                return 1

    print("ok: lifecycle barrier covers limits, check mode, and fail-fast execution")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
