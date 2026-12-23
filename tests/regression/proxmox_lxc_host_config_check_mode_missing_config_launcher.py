#!/usr/bin/env python3
"""Regression test for proxmox_lxc_host_config dry-run semantic decisions."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]
PLAYBOOK = (
    REPO_ROOT
    / "tests"
    / "regression"
    / "fixtures"
    / "proxmox_lxc_host_config_check_mode_missing_config_test.yml"
)
ANSIBLE_PLAYBOOK = ansible_playbook_command()

# Container 4202 has no config file yet; 4203 exists and diverges.
SEEDS = {
    "4202.pct-calls": "",
    "4203.pct-calls": "",
    "4203.conf": """\
arch: amd64
hostname: missing-config-host
memory: 2048
unprivileged: 1
lxc.idmap: u 0 200000 65536
rootfs: local-lvm:vm-4203-disk-0,size=16G
mp0: /srv/old-media,mp=/media
lxc.environment: NVIDIA_VISIBLE_DEVICES=all
lxc.sysctl.net.ipv4.conf.all.forwarding = 1
lxc.apparmor.profile: generated
""",
    "pct": """\
#!/bin/sh
echo "$*" >> "$(dirname "$0")/$2.pct-calls"
if [ "$1" != config ]; then
  echo "check mode must not execute mutating pct command: $*" >&2
  exit 99
fi
echo "features: fuse=1"
echo "rootfs: local-lvm:vm-$2-disk-0,size=8G"
""",
}


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="proxmox-lxc-host-config-check-") as temp_root:
        for name, content in SEEDS.items():
            (Path(temp_root) / name).write_text(content, encoding="utf-8")
        (Path(temp_root) / "pct").chmod(0o755)

        proc = subprocess.run(
            [*ANSIBLE_PLAYBOOK, str(PLAYBOOK), "--check", "-e", f"temp_root={temp_root}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": f"{temp_root}:{os.environ['PATH']}"},
        )

    output = f"{proc.stdout}\n{proc.stderr}"

    if proc.returncode != 0:
        print("playbook failed unexpectedly", file=sys.stderr)
        print(output, file=sys.stderr)
        return 1

    print("ok: proxmox_lxc_host_config makes semantic decisions without check-mode mutation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
