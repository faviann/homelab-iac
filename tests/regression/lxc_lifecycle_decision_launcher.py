#!/usr/bin/env python3
"""Thin runner for the Ansible-native semantic lifecycle facade fixture."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests" / "regression" / "fixtures"
ASSETS = FIXTURES / "lxc_lifecycle_facade_assets"
INVENTORY = FIXTURES / "lxc_lifecycle_facade_inventory.yml"
PLAYBOOK = FIXTURES / "lxc_lifecycle_decision_test.yml"
ANSIBLE_PLAYBOOK = ansible_playbook_command(supplies_own_inventory=True)


def main() -> int:
    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    scenarios = inventory["all"]["children"]["lifecycle_scenarios"]["hosts"]
    with tempfile.TemporaryDirectory(prefix="lxc-lifecycle-facade-") as temp_dir:
        state_dir = Path(temp_dir)
        for scenario in scenarios.values():
            for suffix, content in (
                ("state", scenario["lifecycle_runtime_state"]),
                ("events", ""),
                ("address", scenario.get("lifecycle_guest_address", "")),
            ):
                (state_dir / f"{scenario['lifecycle_vmid']}.{suffix}").write_text(
                    content, encoding="utf-8"
                )

        env = os.environ.copy()
        env["PATH"] = f"{ASSETS / 'bin'}:{env['PATH']}"
        # One fork per scenario host: the semantic scenarios are isolated
        # per-vmid, so the whole matrix advances one task-wave at a time.
        env["ANSIBLE_FORKS"] = "25"
        # Rendering thousands of ok/skipped results dominates controller time;
        # hide them. Failed tasks still print in full with their scenario names.
        env["ANSIBLE_DISPLAY_OK_HOSTS"] = "false"
        env["ANSIBLE_DISPLAY_SKIPPED_HOSTS"] = "false"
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
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            env=env,
        )
    if proc.returncode != 0:
        print("lifecycle semantic scenarios failed", file=sys.stderr)
        print(f"{proc.stdout}\n{proc.stderr}", file=sys.stderr)
        return 1

    print("ok: lifecycle facade publishes semantic results and plans remain command-local")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
