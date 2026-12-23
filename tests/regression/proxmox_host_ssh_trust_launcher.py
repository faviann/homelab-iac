#!/usr/bin/env python3
"""Regression test: Proxmox trust means the fleet key itself authenticates.

Runs the real prerequisite playbook with the real ssh client against an
unprivileged real sshd, so only the credential that actually logs in decides.
Both runs here must refuse. `inspect_command_launcher.py` proves the accepted
login and the anchor it records, in its connectivity check.
"""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from ansible_test_helper import (
    SSHD,
    ansible_playbook_command,
    local_sshd,
    write_fleet_key,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
# The planning playbook, whose first import is proxmox-host-prerequisites.yml, so
# a refusal here also stops planning.
PLAYBOOK = REPO_ROOT / "playbooks" / "validate-infrastructure.yml"

INVENTORY = """
all:
  vars:
    proxmox_api_host: 127.0.0.1
    proxmox_pct_delegate_host: localhost
    proxmox_ssh_port: {port}
    proxmox_ssh_user: {user}
    proxmox_validate_pct: false
  children:
    lxcs:
      hosts:
        guest:
          proxmox_lxc_overrides: {{vmid: 7401}}
"""

# ssh reads ~/.ssh/config from the passwd home, which a fixture must not touch.
# This stands in for it: the operator's ssh_config, applied first, so any -F the
# caller passes still takes precedence as it would over the real file.
SSH_WRAPPER = """#!/bin/sh
exec '{ssh}' -F '{root}/operator_ssh_config' "$@"
"""

# Two ways another key could answer for the fleet key: a named identity, and a
# connection that identity already opened. The agent below offers it a third way.
OPERATOR_SSH_CONFIG = """
Host *
  IdentityFile {other_key}
  StrictHostKeyChecking no
  UserKnownHostsFile /dev/null
  ControlMaster auto
  ControlPath {root}/%C
  ControlPersist 60
"""

# The Proxmox host double. Any call means a play after the trust check ran.
PCT = """#!/bin/sh
touch '{pct_called}'
"""


def write_executable(path: Path, source: str) -> None:
    path.write_text(source)
    path.chmod(0o755)


def main() -> int:
    if not SSHD.exists():
        print(f"this regression needs a real sshd at {SSHD}", file=sys.stderr)
        return 1

    # A short root keeps ControlPath sockets under the Unix socket length limit.
    with tempfile.TemporaryDirectory(prefix="pxtrust-", dir="/tmp") as temp_dir:
        root = Path(temp_dir)
        home = root / "home"
        fleet_key = write_fleet_key(home)
        other_key = write_fleet_key(root / "elsewhere")
        fleet_known_hosts = home / ".ansible" / "known_hosts"
        authorized_keys = root / "authorized_keys"
        pct_called = root / "pct-called"
        bin_dir = root / "bin"
        bin_dir.mkdir()
        write_executable(bin_dir / "ssh", SSH_WRAPPER.format(ssh=shutil.which("ssh"), root=root))
        write_executable(bin_dir / "pct", PCT.format(pct_called=pct_called))
        (root / "operator_ssh_config").write_text(
            OPERATOR_SSH_CONFIG.format(other_key=other_key, root=root)
        )
        env = {
            **os.environ,
            "HOME": str(home),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOMELAB_IAC_LIFECYCLE_WRAPPER": "1",
            "ANSIBLE_INVENTORY": str(root / "inventory.yml"),
            "ANSIBLE_COLLECTIONS_PATH": str(root / "empty-collections"),
            "ANSIBLE_COLLECTIONS_SCAN_SYS_PATH": "false",
        }
        # The keys in a developer's own agent would use up the login attempts.
        env.pop("SSH_AUTH_SOCK", None)

        with local_sshd(root) as port:
            login = f"{getpass.getuser()}@127.0.0.1"
            (root / "inventory.yml").write_text(
                INVENTORY.format(port=port, user=getpass.getuser())
            )

            def refusal_problems() -> list[str]:
                """Run the playbook and say how it differs from a plain refusal."""
                result = subprocess.run(
                    [
                        "ssh-agent", "sh", "-c", 'ssh-add -q "$0" && exec "$@"', str(other_key),
                        *ansible_playbook_command(supplies_own_inventory=True), str(PLAYBOOK),
                        # As ./inspect.sh plan runs it. The trust check must not be skipped.
                        "--check",
                    ],
                    cwd=REPO_ROOT,
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    env=env,
                )
                output = f"{result.stdout}\n{result.stderr}"
                problems = []
                if result.returncode == 0:
                    problems.append("the playbook succeeded")
                for fragment in (
                    "fleet key is not trusted",
                    f"{login}:{port}",
                    "./recover.sh proxmox-host-ssh",
                    "will not modify authorized_keys",
                ):
                    if fragment not in output:
                        problems.append(f"the refusal does not say {fragment!r}")
                # Without a terminal, Ansible replaces a prompt with this warning.
                if "Not waiting for response to prompt" in output:
                    problems.append("the check asked for a password")
                if pct_called.exists():
                    problems.append("a guest's host keys were read through Proxmox")
                return [*problems, output] if problems else []

            authorized_keys.write_text(other_key.with_suffix(".pub").read_text())
            shared_connection = [str(bin_dir / "ssh"), "-p", str(port), login]
            subprocess.run([*shared_connection, "true"], check=True, stdin=subprocess.DEVNULL, env=env)
            problems = refusal_problems()
            subprocess.run([*shared_connection, "-O", "exit"], capture_output=True, env=env)
            if problems:
                print("with only another key trusted:", *problems, sep="\n", file=sys.stderr)
                return 1

            authorized_keys.write_text(fleet_key.with_suffix(".pub").read_text())
            changed_anchor = f"[127.0.0.1]:{port} {other_key.with_suffix('.pub').read_text()}"
            fleet_known_hosts.write_text(changed_anchor)
            problems = refusal_problems()
            if fleet_known_hosts.read_text() != changed_anchor:
                problems.append("the anchor was replaced")
            if problems:
                print("with a changed Proxmox host key:", *problems, sep="\n", file=sys.stderr)
                return 1

    print(
        "ok: Proxmox trust holds only when the fleet key itself "
        "authenticates to the configured target that presents its anchored key"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
