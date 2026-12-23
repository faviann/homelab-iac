"""Regression test for the config/lxc_github_keys role."""

from __future__ import annotations

from pathlib import Path
import subprocess

from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]
PLAYBOOK = REPO_ROOT / "tests/regression/fixtures/lxc_github_keys_test.yml"


def test_lxc_github_keys(tmp_path: Path) -> None:
    result = subprocess.run(
        ansible_playbook_command(str(PLAYBOOK), "-e", f"temp_root={tmp_path}"),
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
