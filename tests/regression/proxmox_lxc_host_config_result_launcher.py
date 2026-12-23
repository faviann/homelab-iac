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
FIXTURES = REPO_ROOT / "tests" / "regression" / "fixtures"
ANSIBLE_PLAYBOOK = ansible_playbook_command()

# The exhaustive authoritative/reorder/reduction sequence runs once, under a
# single locale. Only the comparison seams are locale-sensitive, and they are
# reached by any converged reconciliation, so the alternate locale runs the
# narrow converged fixture instead of repeating unrelated lifecycle
# transitions.
SCENARIOS = (
    ("C.UTF-8", FIXTURES / "proxmox_lxc_host_config_test.yml"),
    ("en_US.UTF-8", FIXTURES / "proxmox_lxc_host_config_locale_test.yml"),
)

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

# The fixture's containers: 4201 diverges, 4202 holds the desired state in
# another order, and 4203 starts like 4202 but has everything managed removed.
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
mp1: /srv/legacy,mp=/legacy
lxc.mount.entry: /dev/net/tun dev/net/tun none create=file,bind,optional
lxc.mount.entry: /dev/net/tun dev/net/tun none bind
lxc.sysctl.net.ipv4.ip_forward = 0
lxc.sysctl.net.ipv4.conf.all.forwarding = 1
lxc.apparmor.profile: generated
lxc.environment: NVIDIA_VISIBLE_DEVICES=none
lxc.environment: NVIDIA_DRIVER_CAPABILITIES=utility
lxc.environment: NVIDIA_REQUIRE_CUDA=cuda>=12.0
""" + SECTIONS
REORDERED_CONFIG = """\
lxc.hook.mount: /usr/share/lxc/hooks/nvidia
lxc.environment: NVIDIA_DRIVER_CAPABILITIES=video,compute,utility
memory: 2048
lxc.sysctl.net.ipv6.conf.all.forwarding = 1
lxc.mount.entry: /dev/net/tun dev/net/tun none create=file,bind
mp0: /srv/media,backup=0,ro=1,mp=/media
rootfs: local-lvm:contract-disk,size=16G
lxc.idmap: u 0 100000 65536
lxc.apparmor.profile: unconfined
hostname: contract-host
lxc.environment: NVIDIA_VISIBLE_DEVICES=all
arch: amd64
lxc.idmap: g 0 100000 65536
lxc.hook.pre-start: sh -c '[ ! -f /dev/nvidia0 ] && /usr/bin/nvidia-modprobe -c0 -u'
unprivileged: 1
lxc.sysctl.net.ipv4.ip_forward = 1
""" + SECTIONS
SEEDS = {
    "4201.conf": DIVERGED_CONFIG,
    "4201.pct-config": "features: fuse=1,nesting=1\nrootfs: local-lvm:contract-disk,size=8G\n",
    "4202.conf": REORDERED_CONFIG,
    "4202.pct-config": "features: nesting=1,keyctl=1\nrootfs: local-lvm:contract-disk,size=15872M\n",
    "4203.conf": REORDERED_CONFIG,
    "4203.pct-config": "features: nesting=1,keyctl=1\nrootfs: local-lvm:contract-disk,size=1T\n",
    # After its restart, 4201 hangs on guest commands and 4203 refuses two.
    "pct": """\
#!/bin/sh
container=$(dirname "$0")/$2
echo "$*" >> "$container.pct-calls"
case "$1 $2" in
  config*) cat "$container.pct-config" ;;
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
    for locale_name, playbook in SCENARIOS:
        with tempfile.TemporaryDirectory(prefix="proxmox-lxc-host-config-") as temp_root:
            for name, content in SEEDS.items():
                (Path(temp_root) / name).write_text(content, encoding="utf-8")
            (Path(temp_root) / "pct").chmod(0o755)

            env = os.environ.copy()
            env.update(
                LANG=locale_name, LC_ALL=locale_name, PATH=f"{temp_root}:{env['PATH']}"
            )
            proc = subprocess.run(
                [*ANSIBLE_PLAYBOOK, str(playbook), "-e", f"temp_root={temp_root}"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                env=env,
            )

        output = f"{proc.stdout}\n{proc.stderr}"

        if proc.returncode != 0:
            print(
                f"{playbook.name} failed unexpectedly under {locale_name}",
                file=sys.stderr,
            )
            print(output, file=sys.stderr)
            return 1

    print(
        "ok: proxmox_lxc_host_config is authoritative and reorder-safe under "
        "C.UTF-8, and its managed comparisons stay converged under en_US.UTF-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
