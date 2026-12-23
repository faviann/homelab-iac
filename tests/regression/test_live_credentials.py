"""Credential consumers load the vault."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

from ansible.parsing.vault import VaultLib, VaultSecret
import yaml

from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]
PASSPHRASE = "controlled-vault-password"
CREDENTIALS = {
    "vault_proxmox_api_user": "controlled-user@pam",
    "vault_proxmox_api_token_id": "controlled-token-id",
    "vault_proxmox_api_token_secret": "controlled-api-token-value",
}
MISSING = {name: CREDENTIALS[name] for name in list(CREDENTIALS)[:2]}
# Each host's vault, and the passphrase that encrypts it.
VAULTS = {
    "valid": (CREDENTIALS, PASSPHRASE),
    "missing": (MISSING, PASSPHRASE),
    "placeholder": (
        {**CREDENTIALS, "vault_proxmox_api_token_secret": "<REPLACE_ME>"}, PASSPHRASE,
    ),
    "wrong-passphrase": (CREDENTIALS, "another-vault-password"),
}


def test_api_consumer_checks_credentials_before_effects(tmp_path: Path) -> None:
    password = tmp_path / "vault-pass"
    password.write_text(PASSPHRASE, encoding="utf-8")
    playbook = tmp_path / "playbook.yml"
    playbook.write_text(yaml.safe_dump([{
        "hosts": "all",
        "gather_facts": False,
        "tasks": [{
            "block": [
                {"ansible.builtin.include_tasks": str(
                    REPO_ROOT / "playbooks/tasks/proxmox_api_credentials.yml"
                )},
                {"ansible.builtin.copy": {
                    "content": "effect", "dest": "{{ inventory_dir }}/effect",
                }},
            ],
            "rescue": [{"ansible.builtin.copy": {
                "content": "{{ ansible_failed_result.msg }}", "dest": "{{ inventory_dir }}/refusal",
            }}],
        }],
    }]), encoding="utf-8")
    command = [*ansible_playbook_command(supplies_own_inventory=True), str(playbook)]
    # The vault is read from beside each host's own inventory file.
    for host, (credentials, passphrase) in VAULTS.items():
        directory = tmp_path / host
        directory.mkdir()
        vault = VaultLib([("default", VaultSecret(passphrase.encode()))])
        (directory / "vault.yml").write_bytes(vault.encrypt(yaml.safe_dump(credentials)))
        inventory = directory / "inventory.yml"
        inventory.write_text(yaml.safe_dump({"all": {"hosts": {host: {
            "ansible_connection": "local",
            "proxmox_api_user": "{{ vault_proxmox_api_user }}",
            "proxmox_api_token_id": "{{ vault_proxmox_api_token_id }}",
            "proxmox_api_token_secret": "{{ vault_proxmox_api_token_secret }}",
            "unselected_service_secret": "{{ vault_unselected_service_secret }}",
        }}}}), encoding="utf-8")
        command += ["-i", str(inventory)]
    result = subprocess.run(
        [*command, "-vvv", "--diff"],
        cwd=REPO_ROOT,
        env={**os.environ, "ANSIBLE_VAULT_PASSWORD_FILE": str(password)},
        capture_output=True, text=True,
    )
    output = result.stdout + result.stderr
    for credential in CREDENTIALS.values():
        assert credential not in output
    assert result.returncode == 0, output
    accepted = {host for host in VAULTS if (tmp_path / host / "effect").exists()}
    assert accepted == {"valid"}, output
    for host in VAULTS.keys() - accepted:
        refusal = (tmp_path / host / "refusal").read_text(encoding="utf-8")
        assert "Proxmox API credentials require" in refusal, f"{host}\n{output}"
