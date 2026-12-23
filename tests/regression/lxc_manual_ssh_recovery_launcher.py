#!/usr/bin/env python3
"""Regression test for minimal manual LXC SSH recovery."""

from __future__ import annotations

import base64
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from ansible_test_helper import (
    ansible_playbook_command,
    local_ssh_port,
    write_fleet_key,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
PLAYBOOK = REPO_ROOT / "playbooks" / "add-ssh-keys-to-lxcs.yml"
ANSIBLE_PLAYBOOK = ansible_playbook_command(supplies_own_inventory=True)


def main() -> int:
    with (
        tempfile.TemporaryDirectory(prefix="lxc-manual-ssh-recovery-") as temp_dir,
        local_ssh_port() as ssh_port,
    ):
        temp_root = Path(temp_dir)
        home = temp_root / "home"
        public_key = Path(f"{write_fleet_key(home)}.pub")
        encoded_public_key = base64.b64encode(
            public_key.read_text().strip().encode()
        ).decode()

        log = temp_root / "proxmox-calls.log"
        ssh = temp_root / "ssh"
        ssh.write_text(f"#!/bin/sh\necho 'trust host' >> '{log}'\n")
        ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)

        pct = temp_root / "pct"
        pct.write_text(
            "#!/bin/sh\n"
            "call=$1\n"
            "case \"$1 $2\" in\n"
            "  status*) echo 'status: running' ;;\n"
            "  'config 4201') echo 'hostname: recovery-host' ;;\n"
            "  'config 4202') echo 'hostname: unrelated-invalid-host' ;;\n"
            "  'config 4203') echo 'hostname: unselected-host' ;;\n"
            "  exec*)\n"
            "    for last_argument do :; done\n"
            "    case \"$*\" in\n"
            "      *ssh_host_*) call=pin; echo 'ssh-ed25519 AAAA' ;;\n"
            f"      *) [ \"$last_argument\" = '{encoded_public_key}' ] || exit 97\n"
            "         call=key; echo 'CHANGED=1' ;;\n"
            "    esac\n"
            "    ;;\n"
            "  *) exit 99 ;;\n"
            "esac\n"
            f"echo \"$call $2\" >> '{log}'\n"
        )
        pct.chmod(pct.stat().st_mode | stat.S_IXUSR)

        inventory = temp_root / "inventory.yml"
        inventory.write_text(
            "all:\n"
            "  vars:\n"
            "    ansible_connection: local\n"
            "    ansible_python_interpreter: '{{ ansible_playbook_python }}'\n"
            "    proxmox_pct_delegate_host: localhost\n"
            "    proxmox_api_host: localhost\n"
            "    proxmox_host: 127.0.0.1\n"
            f"    proxmox_ssh_port: {ssh_port}\n"
            "    proxmox_validate_pct: false\n"
            "    proxmox_default_storage: ''\n"
            "    proxmox_lxc_global_defaults:\n"
            "      node: ''\n"
            "      ostemplate: ''\n"
            "    proxmox_lxc_group_defaults:\n"
            "      cores: 0\n"
            "      memory: 1\n"
            "      disk: ''\n"
            "      netif: {}\n"
            "  children:\n"
            "    lxcs:\n"
            "      hosts:\n"
            "        recovery-host:\n"
            "          proxmox_lxc_overrides:\n"
            "            vmid: 4201\n"
            "            hostname: recovery-host\n"
            "        unrelated-invalid-host:\n"
            "          docker_enabled: true\n"
            "          docker_agents_enabled: true\n"
            "          traefik_kop_enabled: true\n"
            "          proxmox_lxc_overrides:\n"
            "            vmid: 4202\n"
            "            hostname: unrelated-invalid-host\n"
            "        unselected-host:\n"
            "          proxmox_lxc_overrides:\n"
            "            vmid: 4203\n"
            "            hostname: unselected-host\n"
        )

        env = os.environ.copy()
        # The resolver reads the canonical HOME-relative fleet key, so the run
        # must use the staged one rather than the operator's own key.
        env["HOME"] = str(home)
        env["PATH"] = f"{temp_root}:{env['PATH']}"
        env["ANSIBLE_COLLECTIONS_PATH"] = str(temp_root / "empty-collections")
        env["ANSIBLE_COLLECTIONS_SCAN_SYS_PATH"] = "false"
        env["HOMELAB_IAC_LIFECYCLE_WRAPPER"] = "1"
        # What ./recover.sh ssh-keys --limit passes.
        limit = "recovery-host,unrelated-invalid-host"
        result = subprocess.run(
            [
                *ANSIBLE_PLAYBOOK, "-i", str(inventory), str(PLAYBOOK),
                "--limit", limit, "-e", f"prerequisite_target_pattern={limit}",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            env=env,
        )
        output = f"{result.stdout}\n{result.stderr}"
        if result.returncode != 0:
            print("manual recovery failed unexpectedly", file=sys.stderr)
            print(output, file=sys.stderr)
            return 1

        # Trust is checked once, before any guest is touched. Each guest is then
        # pinned before the injector inspects it, installs the key, and reads it back.
        calls = [line.split() for line in log.read_text().splitlines()]
        per_guest = {
            vmid: [call for call, target in calls[1:] if target == vmid]
            for _, vmid in calls[1:]
        }
        expected = ["pin", "status", "config", "key", "key"]
        if calls[0] != ["trust", "host"] or per_guest != {"4201": expected, "4202": expected}:
            print(f"unexpected Proxmox calls: {calls}", file=sys.stderr)
            print(output, file=sys.stderr)
            return 1

    print("ok: enrollment ignores unrelated invalid desired infrastructure")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
