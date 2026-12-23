"""Run each standalone lifecycle launcher as one test.

The scenarios and their assertions live in the launchers and the Ansible
fixtures they execute (ADR-0007). `./validate.sh lifecycle` selects from here.
A new `*_launcher.py` file beside this one is picked up without registration.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest


HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]

# Both discriminate on elapsed time, so nothing else may run beside them.
TIMING_SENSITIVE = {
    "lifecycle_run_lock_launcher.py",
    "proxmox_lxc_host_config_readiness_deadline_launcher.py",
}


@pytest.mark.parametrize(
    "launcher",
    [
        pytest.param(
            path.name, marks=pytest.mark.serial if path.name in TIMING_SENSITIVE else ()
        )
        for path in sorted(HERE.glob("*_launcher.py"))
    ],
)
def test_launcher(launcher: str) -> None:
    # Launchers write facts for made-up hosts and pin host keys under HOME, so
    # each gets its own of both. tmp_path is too long for the ssh sockets there.
    with tempfile.TemporaryDirectory(prefix="launcher-") as scratch:
        result = subprocess.run(
            [sys.executable, str(HERE / launcher)],
            cwd=REPO_ROOT,
            env={
                **os.environ,
                "ANSIBLE_CACHE_PLUGIN_CONNECTION": f"{scratch}/fact-cache",
                "HOME": f"{scratch}/home",
            },
        )
    assert result.returncode == 0, f"{launcher} exited {result.returncode}"
