#!/usr/bin/env python3
"""Regression test for Hawser defaults."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]
PLAYBOOK = REPO_ROOT / "tests" / "regression" / "fixtures" / "hawser_standard_remote_default_test.yml"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="hawser-standard-remote-default-") as root:
        proc = subprocess.run(
            [*ansible_playbook_command(), str(PLAYBOOK), "-e", f"temp_root={root}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            # The fixture's fake hosts must not reach the caller's fact cache.
            env={**os.environ, "ANSIBLE_CACHE_PLUGIN_CONNECTION": f"{root}/fact-cache"},
        )
    if proc.returncode != 0:
        print(f"Hawser playbook failed:\n{proc.stdout}\n{proc.stderr}", file=sys.stderr)
        return 1

    print("ok: Hawser renders on remote Docker hosts, requires its token, and skips portal")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
