"""The live boundary's failure paths that a whole wrapper run cannot reach quickly."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import live_execution  # noqa: E402


def test_a_proxmox_that_never_answers_stops_the_run_and_the_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    pid_file = tmp_path / "ssh.pid"
    ssh = tmp_path / "ssh"
    ssh.write_text(f"#!/bin/bash\necho $$ >{pid_file}\nexec sleep 60\n", encoding="utf-8")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(live_execution, "FLEET_LOCK_TIMEOUT_SECONDS", 1)

    with pytest.raises(SystemExit) as stop, live_execution.fleet_lock():
        pytest.fail("the lock was granted without an answer")

    assert stop.value.code == 1
    assert (
        "proxmox: lock check failed (no answer within 1s); this run not started"
        in capfd.readouterr().err
    )
    assert not Path(f"/proc/{pid_file.read_text().strip()}").exists()


@pytest.mark.parametrize(
    ("playbook", "configured", "expected"),
    [
        ("site.yml", None, "default"),
        ("site.yml", "/operator/vault-pass", "/operator/vault-pass"),
        ("playbooks/lab-connectivity.yml", "/operator/vault-pass", None),
        ("playbooks/lab-connectivity.yml", None, None),
    ],
)
def test_only_a_playbook_that_reads_the_vault_gets_its_password_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, playbook, configured, expected
) -> None:
    monkeypatch.setattr(live_execution, "FLEET_STATE", tmp_path)
    (tmp_path / "vault-pass").write_text("fixture\n", encoding="utf-8")
    monkeypatch.delenv("ANSIBLE_VAULT_PASSWORD_FILE", raising=False)
    if configured:
        monkeypatch.setenv("ANSIBLE_VAULT_PASSWORD_FILE", configured)

    environment = live_execution.playbook_environment(playbook)

    default = str(tmp_path / "vault-pass")
    assert environment.get("ANSIBLE_VAULT_PASSWORD_FILE") == (
        default if expected == "default" else expected
    )
