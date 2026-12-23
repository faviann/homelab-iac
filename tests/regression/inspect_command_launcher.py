#!/usr/bin/env python3
"""The inspection operations that reach a host, against local servers.

tests/unit/test_live_command.py proves what the command accepts and runs.
"""

from __future__ import annotations

import getpass
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from ansible_test_helper import local_sshd, write_fleet_key
from proxmox_api_fixture import (
    LXC_API_PATHS,
    generate_localhost_certificate,
    local_proxmox_server,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
INSPECT = REPO_ROOT / "inspect.sh"
CONTROLLED_API_USER = "inspect-fixture-user@pam"
CONTROLLED_API_TOKEN_ID = "inspect-fixture-token-id"
CONTROLLED_API_TOKEN_SECRET = "inspect-fixture-token-secret"


def run_inspect(
    *arguments: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    # Assert completed command behavior, independent of process scheduling.
    return subprocess.run(
        [str(INSPECT), *arguments],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=env or os.environ.copy(),
    )


def live_fixture_environment(temp_root: Path, inventory_source: str) -> dict[str, str]:
    home = temp_root / "home"
    home.mkdir()
    write_fleet_key(home)
    inventory = temp_root / "inventory.yml"
    inventory.write_text(inventory_source, encoding="utf-8")
    vault_password = temp_root / "vault-pass"
    vault_password.write_text("unused-fixture-placeholder\n", encoding="utf-8")
    # Keep the public inspect grammar intact; inject fixture prerequisites only
    # at the Ansible invocation, where extra vars override production play vars.
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "ANSIBLE_INVENTORY": str(inventory),
            "ANSIBLE_VAULT_PASSWORD_FILE": str(vault_password),
            "ANSIBLE_COLLECTIONS_PATH": str(temp_root / "empty-collections"),
            "ANSIBLE_COLLECTIONS_SCAN_SYS_PATH": "false",
        }
    )
    return env


# Beside a copy of the production group_vars/all/proxmox.yml, which it follows
# alphabetically and so overrides.
CONNECTIVITY_PROXMOX = """
proxmox_api_host: 127.0.0.1
proxmox_pct_delegate_host: localhost
proxmox_ssh_port: {proxmox_port}
proxmox_ssh_user: {user}
proxmox_validate_pct: false
"""

CONNECTIVITY_INVENTORY = """
all:
  children:
    lxcs:
      vars:
        ansible_connection: ssh
        ansible_port: {guest_port}
        ansible_user: {user}
        ansible_ssh_private_key_file: "~/.ansible/ssh/proxmox_lxc"
        ansible_ssh_common_args: -F /dev/null
      hosts:
        pinned:
          ansible_host: 127.0.0.1
          proxmox_lxc_overrides: {{vmid: 7401}}
        impostor:
          ansible_host: localhost
          proxmox_lxc_overrides: {{vmid: 7402}}
        unreadable:
          ansible_host: 127.0.0.1
          proxmox_lxc_overrides: {{vmid: 7403}}
        stopped:
          ansible_host: localhost
          ansible_port: {proxmox_port}
          proxmox_lxc_overrides: {{vmid: 7404}}
"""

# The Proxmox host double: what each guest's host keys are, read by VMID.
CONNECTIVITY_PCT = """#!/bin/sh
case "$1 $2" in
  "exec 7401") cat '{guest_key}' ;;
  "exec 7402") cat '{other_key}' ;;
  "status 7403") echo 'status: running' ;;
  "status 7404") echo 'status: stopped' ;;
  *) exit 1 ;;
esac
"""


def assert_connectivity_trusts_only_keys_pinned_through_proxmox() -> None:
    """One real sshd stands in for Proxmox, another for every guest.

    The pinned guest starts with a stale fleet entry and must connect. The
    impostor presents a key other than the one Proxmox reports and must be
    unreachable. A running guest whose keys cannot be read fails before any
    connection. A stopped guest gets no entry and does not fail the pin. None
    of it reads the vault, which here cannot be decrypted.
    """
    # A short root keeps ControlPath sockets under the Unix socket length limit.
    with tempfile.TemporaryDirectory(prefix="pxpin-", dir="/tmp") as temp_dir:
        temp_root = Path(temp_dir)
        env = live_fixture_environment(temp_root, "")
        home = temp_root / "home"
        servers = {name: temp_root / name for name in ("proxmox", "guest")}
        bin_dir = temp_root / "bin"
        bin_dir.mkdir()
        for server in servers.values():
            server.mkdir()
            (server / "authorized_keys").write_text(
                (home / ".ansible/ssh/proxmox_lxc.pub").read_text()
            )
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
        env["ANSIBLE_VAULT_PASSWORD_FILE"] = str(temp_root / "missing-vault-pass")
        env.pop("SSH_AUTH_SOCK", None)
        (temp_root / "vault.yml").write_text(
            "$ANSIBLE_VAULT;1.1;AES256\ninvalid-unrelated-ciphertext\n"
        )
        group_vars = temp_root / "group_vars" / "all"
        group_vars.mkdir(parents=True)
        (group_vars / "proxmox.yml").write_bytes(
            (REPO_ROOT / "inventory/group_vars/all/proxmox.yml").read_bytes()
        )
        guest_public_key = servers["guest"] / "host_key.pub"
        other_public_key = servers["proxmox"] / "host_key.pub"
        pct = bin_dir / "pct"
        pct.write_text(
            CONNECTIVITY_PCT.format(guest_key=guest_public_key, other_key=other_public_key)
        )
        pct.chmod(0o755)
        with (
            local_sshd(servers["proxmox"]) as proxmox_port,
            local_sshd(servers["guest"]) as guest_port,
        ):
            (group_vars / "zz_fixture.yml").write_text(
                CONNECTIVITY_PROXMOX.format(proxmox_port=proxmox_port, user=getpass.getuser())
            )
            (temp_root / "inventory.yml").write_text(
                CONNECTIVITY_INVENTORY.format(
                    guest_port=guest_port, proxmox_port=proxmox_port, user=getpass.getuser()
                )
            )
            guest_key = " ".join(guest_public_key.read_text().split()[:2])
            other_key = " ".join(other_public_key.read_text().split()[:2])
            pinned_entry = f"[127.0.0.1]:{guest_port}"
            fleet_dir = home / ".ansible"
            (fleet_dir / f"known_hosts.127.0.0.1-{guest_port}").write_text(f"{pinned_entry} {other_key}\n")
            (fleet_dir / f"known_hosts.localhost-{proxmox_port}").write_text(
                f"[localhost]:{proxmox_port} {other_key}\n"
            )
            result = subprocess.run(
                [str(INSPECT), "connectivity"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
            )
        output = f"{result.stdout}\n{result.stderr}"
        fleet = {path.name: path.read_text() for path in fleet_dir.glob("known_hosts*")}

    failures = []
    if result.returncode == 0:
        failures.append("connectivity succeeded although targets were unreachable")
    if "SSH reachable: pinned" not in output:
        failures.append("the pinned guest did not connect over its stale entry")
    if fleet.get(f"known_hosts.127.0.0.1-{guest_port}") != f"# pinned\n{pinned_entry} {guest_key}\n":
        failures.append("pinning did not replace the pinned guest's stale entry")
    if (
        "SSH unreachable: impostor" not in output
        or "Host key verification failed" not in output
    ):
        failures.append("the impostor's key was not refused as unreachable")
    if not re.search(r"unreadable\s+:.*failed=1", output) or ": unreadable (" in output:
        failures.append("an unreadable running guest did not fail before connecting")
    if "SSH unreachable: stopped" not in output or "ssh-" in fleet[f"known_hosts.localhost-{proxmox_port}"]:
        failures.append("a stopped guest failed the pin or kept a stale entry")
    # The Proxmox double's own key, recorded by the trust probe on first contact.
    if fleet.get("known_hosts") != f"[127.0.0.1]:{proxmox_port} {other_key}\n":
        failures.append("the trust probe did not record the Proxmox host-key anchor")
    if failures:
        raise AssertionError(
            "\n".join(failures) + f"\n{output}\nfleet known_hosts:\n{fleet}"
        )


def assert_containers_lists_whole_node_only_with_audit_authority() -> None:
    with tempfile.TemporaryDirectory(prefix="inspect-containers-live-") as temp_dir:
        temp_root = Path(temp_dir)
        certificate = temp_root / "certificate.pem"
        private_key = temp_root / "private-key.pem"
        generate_localhost_certificate(certificate, private_key)
        with (
            local_proxmox_server(certificate, private_key) as allowed,
            local_proxmox_server(
                certificate, private_key, denied_audit_paths=("/vms",)
            ) as denied,
        ):
            env = live_fixture_environment(
                temp_root,
                f"""---
all:
  children:
    proxmox_api:
      vars:
        ansible_connection: local
        proxmox_api_host: 127.0.0.1
        proxmox_api_user: {CONTROLLED_API_USER}
        proxmox_api_token_id: {CONTROLLED_API_TOKEN_ID}
        proxmox_api_token_secret: {CONTROLLED_API_TOKEN_SECRET}
        proxmox_default_node: pve-a
        proxmox_verify_ssl: false
      hosts:
        allowed:
          proxmox_api_port: {allowed.server_address[1]}
        denied:
          proxmox_api_port: {denied.server_address[1]}
    lxcs:
      hosts:
        reserved_fixture:
          vmid: 5101
""",
            )
            result = run_inspect("containers", env=env)
    output = f"{result.stdout}\n{result.stderr}"
    if (
        result.returncode == 0
        or "VM.Audit" not in output
        or any(path in denied.requested_paths for path in LXC_API_PATHS)
    ):
        raise AssertionError(f"containers accepted an incomplete observation:\n{output}")
    # Only the allowed host can have listed it: the denied one was never asked.
    if (
        "5105" not in output
        or "removal-request" not in output
        or not re.search(r"allowed\s+:.*failed=0", output)
    ):
        raise AssertionError(f"containers omitted the unreserved node container:\n{output}")
    for credential_value in (
        CONTROLLED_API_USER,
        CONTROLLED_API_TOKEN_ID,
        CONTROLLED_API_TOKEN_SECRET,
    ):
        if credential_value in output:
            raise AssertionError("containers disclosed a controlled credential value")


def assert_credentials_walks_permission_ladder_without_disclosure() -> None:
    with tempfile.TemporaryDirectory(prefix="inspect-credentials-live-") as temp_dir:
        temp_root = Path(temp_dir)
        certificate = temp_root / "certificate.pem"
        private_key = temp_root / "private-key.pem"
        generate_localhost_certificate(certificate, private_key)
        with local_proxmox_server(certificate, private_key) as server:
            env = live_fixture_environment(
                temp_root,
                f"""---
all:
  children:
    proxmox_api:
      hosts:
        api_fixture:
          ansible_connection: local
          proxmox_api_host: 127.0.0.1
          proxmox_api_port: {server.server_address[1]}
          proxmox_api_user: {CONTROLLED_API_USER}
          proxmox_api_token_id: {CONTROLLED_API_TOKEN_ID}
          proxmox_api_token_secret: {CONTROLLED_API_TOKEN_SECRET}
          proxmox_default_node: pve-a
          proxmox_verify_ssl: false
""",
            )
            result = run_inspect("credentials", env=env)
    output = f"{result.stdout}\n{result.stderr}"
    required_results = (
        "API Connectivity:   PASS",
        "Cluster Access:     PASS",
        "Node Access:        PASS",
        "LXC Access:         PASS",
        "API Host:           127.0.0.1:",
    )
    if result.returncode != 0 or not all(value in output for value in required_results):
        raise AssertionError(f"credentials did not complete its permission ladder:\n{output}")
    for credential_value in (
        CONTROLLED_API_USER,
        CONTROLLED_API_TOKEN_ID,
        CONTROLLED_API_TOKEN_SECRET,
    ):
        if credential_value in output:
            raise AssertionError("credentials disclosed a controlled credential value")


def main() -> int:
    try:
        assert_connectivity_trusts_only_keys_pinned_through_proxmox()
        assert_containers_lists_whole_node_only_with_audit_authority()
        assert_credentials_walks_permission_ladder_without_disclosure()
    except AssertionError as error:
        print(error, file=sys.stderr)
        return 1
    print("ok: inspect command exposes read-only managed-host diagnostics")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
