#!/usr/bin/env python3
"""Thin runner for fleet preflight behavior through the lifecycle facade."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from ansible_test_helper import ansible_playbook_command
from proxmox_api_fixture import (
    COMMON_OBSERVATION,
    generate_localhost_certificate,
    local_proxmox_server,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests" / "regression" / "fixtures"
INVENTORY = FIXTURES / "lxc_fleet_preflight_inventory.yml"
PLAYBOOK = FIXTURES / "lxc_fleet_preflight_test.yml"
STANDALONE_PLAYBOOK = FIXTURES / "lxc_standalone_validation_test.yml"
ANSIBLE_PLAYBOOK = ansible_playbook_command(supplies_own_inventory=True)
ENVIRONMENT = {
    **os.environ,
    "ANSIBLE_COLLECTIONS_PATH": str(FIXTURES / "lxc_lifecycle_facade_assets/collections"),
}
DUMMY_API_USER = "dummy@pam"
DUMMY_API_TOKEN_ID = "dummy-token"
DUMMY_API_TOKEN_SECRET = "<REPLACE_ME>"


def run_planning() -> bool:
    with tempfile.TemporaryDirectory(prefix="lxc-fleet-module-") as temp_dir:
        temp_root = Path(temp_dir)
        certificate = temp_root / "certificate.pem"
        private_key = temp_root / "private-key.pem"
        generate_localhost_certificate(certificate, private_key)
        with local_proxmox_server(
            certificate, private_key, denied_audit_paths=("/vms/5103",)
        ) as server:
            port = server.server_address[1]
            observations = {
                name: temp_root / f"{name}.json" for name in ("listed", "failing")
            }
            for name, path in observations.items():
                path.write_text(
                    json.dumps({
                        "proxmox_vms": COMMON_OBSERVATION,
                        "fail": name == "failing",
                        "expected_arguments": {
                            "api_host": "127.0.0.1",
                            "api_port": port,
                            "api_user": DUMMY_API_USER,
                            "api_token_id": DUMMY_API_TOKEN_ID,
                            "api_token_secret": DUMMY_API_TOKEN_SECRET,
                            "validate_certs": False,
                            "node": None,
                            "type": "lxc",
                        },
                    }),
                    encoding="utf-8",
                )
            extra_vars = {
                "proxmox_api_host": "127.0.0.1",
                "proxmox_api_port": port,
                "proxmox_api_user": DUMMY_API_USER,
                "proxmox_api_token_id": DUMMY_API_TOKEN_ID,
                "proxmox_api_token_secret": DUMMY_API_TOKEN_SECRET,
                # The listing must cover every node, so this must not reach it.
                "proxmox_default_node": "pve-a",
                "proxmox_verify_ssl": False,
                "fleet_failing_observation": str(observations["failing"]),
            }
            proc = subprocess.run(
                [
                    *ANSIBLE_PLAYBOOK, "-i", str(INVENTORY), str(PLAYBOOK),
                    "--extra-vars", json.dumps(extra_vars), "--check",
                    "-vvv",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                env={
                    **ENVIRONMENT,
                    "LIFECYCLE_PROXMOX_OBSERVATION": str(observations["listed"]),
                    # With -vvv, a task without no_log prints its credentials.
                    "ANSIBLE_INJECT_INVOCATION": "true",
                },
            )
        # One listing per targeted set, in check mode too, and none for the set
        # whose permission check failed.
        calls = {
            name: path.with_suffix(".calls").read_text(encoding="utf-8").splitlines()
            if path.with_suffix(".calls").exists() else []
            for name, path in observations.items()
        }
    output = f"{proc.stdout}\n{proc.stderr}"
    one_listing = [json.dumps({"check_mode": True})]
    if (
        proc.returncode == 0
        and calls == {"listed": one_listing, "failing": one_listing}
        and len(server.requested_paths) == 5
        and not any(value in output for value in (
            DUMMY_API_USER, DUMMY_API_TOKEN_ID, DUMMY_API_TOKEN_SECRET
        ))
    ):
        return True
    print(f"fleet preflight planning failed: {calls=} {server.requested_paths=}", file=sys.stderr)
    print(output, file=sys.stderr)
    return False


def main() -> int:
    if not run_planning():
        return 1

    site_documents = yaml.safe_load((REPO_ROOT / "site.yml").read_text(encoding="utf-8"))
    if any(
        document.get("ansible.builtin.import_playbook")
        == "playbooks/validate-infrastructure.yml"
        or "validation" in document.get("tags", [])
        for document in site_documents
    ):
        print("site.yml still exposes standalone validation", file=sys.stderr)
        return 1
    lifecycle = (REPO_ROOT / "playbooks" / "lifecycle-lxcs.yml").resolve()
    if not any(
        (REPO_ROOT / imported).resolve() == lifecycle
        for document in site_documents
        for imported in (
            document.get("ansible.builtin.import_playbook"),
            document.get("import_playbook"),
        )
        if imported
    ):
        print("site.yml no longer imports playbooks/lifecycle-lxcs.yml", file=sys.stderr)
        return 1

    proc = subprocess.run(
        [
            *ANSIBLE_PLAYBOOK,
            "-i",
            str(INVENTORY),
            str(STANDALONE_PLAYBOOK),
            "--limit",
            "target_conflict,removal_request,target_a,observed_conflict,observed_name_conflict",
            "--check",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=ENVIRONMENT,
    )
    aggregate_output = f"{proc.stdout}\n{proc.stderr}"
    # Search only the aggregate report, so a fragment printed by the lone-target
    # play or a rescued task cannot stand in for a problem the aggregate dropped.
    aggregate_report = aggregate_output.partition(
        "PLAY [Exercise standalone aggregate lifecycle validation]"
    )[2].partition("Standalone lifecycle validation found")[2]
    aggregate_fragments = (
        "VMID 5199",  # targeted VMID conflict
        "this repository never removes an LXC",  # target-local planning problem
        "'a_missing_vmid_hostname_owner' has no VMID",  # incomplete VMID
        "null_hostname_reservation",  # incomplete hostname
        "empty_hostname_reservation",  # incomplete hostname
        "hostname 'target-a'",  # conflict with a VMID-less reservation
        "missing `default_domain` in inventory/host_vars/missing_domain.yml",  # ordinary configuration failure
        "Observed Proxmox identity conflicts with target 'observed_conflict'.",  # VMID held under another name
        "Observed Proxmox identity conflicts with target 'observed_name_conflict'.",  # name held under another VMID
    )
    missing = [fragment for fragment in aggregate_fragments if fragment not in aggregate_report]
    if proc.returncode == 0 or missing:
        print(f"standalone validation did not aggregate: {missing}", file=sys.stderr)
        print(aggregate_output, file=sys.stderr)
        return 1

    print("ok: fleet preflight shares observations and standalone validation aggregates problems")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
