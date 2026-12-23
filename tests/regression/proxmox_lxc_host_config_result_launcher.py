#!/usr/bin/env python3
"""Regression test for authoritative Proxmox LXC host configuration."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]
PLAYBOOK = REPO_ROOT / "tests/regression/fixtures/proxmox_lxc_host_config_test.yml"
ANSIBLE_PLAYBOOK = ansible_playbook_command()

# Proxmox keeps staged changes and snapshots below the live settings. No line
# here is live, however managed it looks.
SECTIONS = """\

[pve:pending]
mp0: /srv/pending,mp=/media

[before-upgrade]
arch: amd64
lxc.idmap: u 0 300000 65536
lxc.mount.entry: /dev/net/tun dev/net/tun none bind
lxc.environment: NVIDIA_VISIBLE_DEVICES=none
lxc.sysctl.net.ipv4.ip_forward = 0
snaptime: 1700000000
"""

# The fixture's containers:
#   4201 diverges in every category.
#   4202 holds the desired state in another order.
#   4203 starts like 4202 and has everything managed removed.
#   4204 is 4202 with another bind mount and no sections, and is stopped.
#   4205 is edited between the role's read and its write.
#   4206 has no config file, and 4207 has one that cannot be read.
DIVERGED_CONFIG = """\
arch: amd64
hostname: contract-host
memory: 2048
unprivileged: 1
lxc.idmap: u 0 200000 65536
lxc.idmap: g 0 100000 65536
lxc.idmap: u 0 100000 65536
rootfs: local-lvm:contract-disk,size=16G
mp0: /srv/old-media,mp=/media
mp10: /srv/legacy,mp=/legacy
lxc.cgroup2.devices.allow: c 10:200 rwm
lxc.mount.entry: /dev/fuse dev/fuse none bind,optional,create=file
lxc.environment: TZ=UTC
lxc.mount.entry: /dev/net/tun dev/net/tun none create=file,bind,optional
lxc.mount.entry: /dev/net/tun dev/net/tun none bind
lxc.sysctl.net.ipv4.ip_forward = 0
lxc.sysctl.net.ipv4.conf.all.forwarding = 1
lxc.apparmor.profile: generated
lxc.environment: NVIDIA_VISIBLE_DEVICES=none
lxc.environment: NVIDIA_DRIVER_CAPABILITIES=utility
lxc.environment: nvidia_require_cuda=cuda>=12.0
""" + SECTIONS
REORDERED_CONFIG = """\
#café {{ not_a_template }}
lxc.hook.mount: /usr/share/lxc/hooks/nvidia
lxc.environment: NVIDIA_DRIVER_CAPABILITIES=video,compute,utility
memory: 2048
lxc.environment: TZ=UTC
lxc.sysctl.net.ipv6.conf.all.forwarding = 1
lxc.mount.entry: /dev/net/tun dev/net/tun none create=file,bind
mp0: /srv/media,backup=0,ro=1,mp=/media
rootfs: local-lvm:contract-disk,size=16G
lxc.idmap: u 0 100000 65536
lxc.apparmor.profile: unconfined
hostname: contract-host
lxc.mount.entry: /dev/fuse dev/fuse none bind,optional,create=file
lxc.environment: NVIDIA_VISIBLE_DEVICES=all
arch: amd64
lxc.idmap: g 0 100000 65536
lxc.hook.pre-start: sh -c '[ ! -f /dev/nvidia0 ] && /usr/bin/nvidia-modprobe -c0 -u'
unprivileged: 1
lxc.cgroup2.devices.allow: c 10:200 rwm
lxc.sysctl.net.ipv4.ip_forward: 1
""" + SECTIONS
SEEDS = {
    "4201.conf": DIVERGED_CONFIG,
    "4201.pct-config": "features: fuse=1,nesting=1\nrootfs: local-lvm:contract-disk,size=8G\n",
    "4202.conf": REORDERED_CONFIG,
    "4202.pct-config": "features: nesting=1,keyctl=1\nrootfs: local-lvm:contract-disk,size=15872M\n",
    "4203.conf": REORDERED_CONFIG,
    "4203.pct-config": "features: nesting=1,keyctl=1\nrootfs: local-lvm:contract-disk,size=1T\n",
    "4204.conf": REORDERED_CONFIG.removesuffix(SECTIONS).replace("/srv/media,", "/srv/old-media,"),
    "4204.pct-config": "features: nesting=1,keyctl=1\nrootfs: local-lvm:contract-disk,size=16G\n",
    "4205.conf": DIVERGED_CONFIG,
    "4207.conf": DIVERGED_CONFIG,
    # Any checksum taken on the host finds that somebody has just edited 4205.
    "sha1sum": """\
#!/bin/sh
echo "swap: 512" >> "$(dirname "$0")/4205.conf"
exec /usr/bin/sha1sum "$@"
""",
    # After its restart, 4201 hangs on guest commands and 4203 refuses two.
    "pct": """\
#!/bin/sh
container=$(dirname "$0")/$2
echo "$*" >> "$container.pct-calls"
case "$1 $2" in
  config*) cat "$container.pct-config" ;;
  "status 4204") echo "status: stopped" ;;
  status*) echo "status: running" ;;
  set* | resize* | reboot* | "exec 4202") ;;
  "exec 4201") exec sleep 60 ;;
  "exec 4203")
    if [ "$(grep -c '^exec' "$container.pct-calls")" -lt 3 ]; then
      echo "container is not ready for guest commands" >&2
      exit 255
    fi
    ;;
  *)
    echo "unexpected pct args: $*" >&2
    exit 1
    ;;
esac
""",
}


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="proxmox-lxc-host-config-") as temp_root:
        for name, content in SEEDS.items():
            (Path(temp_root) / name).write_text(content, encoding="utf-8")
        for name, mode in (("pct", 0o755), ("sha1sum", 0o755), ("4204.conf", 0o640), ("4207.conf", 0)):
            (Path(temp_root) / name).chmod(mode)

        proc = subprocess.run(
            [*ANSIBLE_PLAYBOOK, str(PLAYBOOK), "-e", f"temp_root={temp_root}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": f"{temp_root}:{os.environ['PATH']}"},
        )

    if proc.returncode != 0:
        print(f"{PLAYBOOK.name} failed unexpectedly", file=sys.stderr)
        print(f"{proc.stdout}\n{proc.stderr}", file=sys.stderr)
        return 1

    print("ok: proxmox_lxc_host_config is authoritative, reorder-safe, and edits only what it manages")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
