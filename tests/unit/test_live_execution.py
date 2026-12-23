"""The live boundary's failure paths that a whole wrapper run cannot reach quickly."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import live_execution  # noqa: E402


def test_a_proxmox_that_never_answers_stops_the_run_and_the_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    ssh = tmp_path / "ssh"
    ssh.write_text("#!/bin/bash\nexec sleep 60\n", encoding="utf-8")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(live_execution, "FLEET_LOCK_TIMEOUT_SECONDS", 1)
    started = []
    await_fleet_lock = live_execution.await_fleet_lock

    def recorded(connection: subprocess.Popen[bytes]) -> None:
        started.append(connection)
        await_fleet_lock(connection)

    monkeypatch.setattr(live_execution, "await_fleet_lock", recorded)

    with pytest.raises(SystemExit) as stop, live_execution.fleet_lock():
        pytest.fail("the lock was granted without an answer")

    assert stop.value.code == 1
    assert (
        "proxmox: lock check failed (no answer within 1s); this run not started"
        in capfd.readouterr().err
    )
    assert started[0].poll() is not None


def test_ctrl_c_while_connecting_ends_the_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ssh ignores Ctrl-C itself, so the wrapper has to end it."""
    ssh = tmp_path / "ssh"
    ssh.write_text("#!/bin/bash\nexec sleep 60\n", encoding="utf-8")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    started = []

    def interrupted(connection: subprocess.Popen[bytes]) -> None:
        started.append(connection)
        raise KeyboardInterrupt

    monkeypatch.setattr(live_execution, "await_fleet_lock", interrupted)

    with pytest.raises(KeyboardInterrupt), live_execution.fleet_lock():
        pytest.fail("the lock was granted")

    assert started[0].poll() is not None


def test_the_fleet_lock_outlives_the_wrappers_hold_while_a_playbook_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wrapper stops waiting when uv dies, but an orphaned playbook still runs."""
    lock = tmp_path / "fleet.lock"
    ssh = tmp_path / "ssh"
    # --close: the lock ends with this process, as a remote lock ends with its connection.
    ssh.write_text(
        f"#!/bin/bash\nexec flock --close {lock} sh -c 'echo acquired; exec cat >/dev/null'\n",
        encoding="utf-8",
    )
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(live_execution, "FLEET_RELEASE_TIMEOUT_SECONDS", 0.2)

    def lock_is_free(wait: float) -> bool:
        return subprocess.run(["flock", "--wait", str(wait), lock, "true"]).returncode == 0

    with live_execution.fleet_lock():
        playbook = subprocess.Popen(["sleep", "60"], close_fds=False)
    try:
        assert not lock_is_free(0.2)
    finally:
        playbook.kill()
        playbook.wait()
    assert lock_is_free(10)


@pytest.mark.parametrize(
    ("uses_vault", "configured", "expected"),
    [
        (True, None, "default"),
        (True, "/operator/vault-pass", "/operator/vault-pass"),
        (False, "/operator/vault-pass", None),
        (False, None, None),
    ],
)
def test_only_a_playbook_that_reads_the_vault_gets_its_password_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uses_vault, configured, expected
) -> None:
    monkeypatch.setattr(live_execution, "FLEET_STATE", tmp_path)
    (tmp_path / "vault-pass").write_text("fixture\n", encoding="utf-8")
    monkeypatch.delenv("ANSIBLE_VAULT_PASSWORD_FILE", raising=False)
    if configured:
        monkeypatch.setenv("ANSIBLE_VAULT_PASSWORD_FILE", configured)

    environment = live_execution.vault_environment(uses_vault)

    default = str(tmp_path / "vault-pass")
    assert environment.get("ANSIBLE_VAULT_PASSWORD_FILE") == (
        default if expected == "default" else expected
    )
