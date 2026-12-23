#!/usr/bin/env python3
"""Regression tests for workstation persistent home mounts."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]
PLAYBOOK = REPO_ROOT / "tests/regression/fixtures/workstation_persistent_home.yml"
MODES = {".local/state/app": 0o700, "repos": 0o755, ".config.json": 0o600}


def apply(
    root: Path, *arguments: str, mount_state: str = "present"
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            *ansible_playbook_command(), str(PLAYBOOK),
            "-e", f"temp_root={root}", "-e", f"mount_state={mount_state}", *arguments,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )


def assert_mounts_declared(root: Path) -> None:
    fstab = (root / "fstab").read_text()
    for name, mode in MODES.items():
        path, target = root / "home" / name, root / "ephemeral/home" / name
        assert path.stat().st_mode & 0o777 == mode
        assert target.stat().st_mode & 0o777 == mode
        assert not path.is_symlink()
        assert f"{target} {path} none bind " in fstab


def test_state_survives_a_rebuilt_home(tmp_path: Path) -> None:
    home, backing = tmp_path / "home", tmp_path / "ephemeral/home"
    home.mkdir()

    fresh = apply(tmp_path)
    assert fresh.returncode == 0, fresh.stdout + fresh.stderr
    assert_mounts_declared(tmp_path)
    assert (backing / ".config.json").read_text() == "{}\n"
    assert backing.stat().st_mode & 0o777 == 0o700
    assert backing.parent.stat().st_mode & 0o777 == 0o700

    # A rebuild replaces the home and fstab; only the backing store survives.
    data = {backing / ".config.json": '{"projects":{}}\n', backing / ".local/state/app/data": "kept"}
    for path, content in data.items():
        path.write_text(content)
        path.chmod(0o644)
    written = {path: path.stat().st_mtime_ns for path in data}
    shutil.rmtree(home)
    home.mkdir()
    (tmp_path / "fstab").unlink()

    rebuilt = apply(tmp_path)
    assert rebuilt.returncode == 0, rebuilt.stdout + rebuilt.stderr
    assert_mounts_declared(tmp_path)

    rerun = apply(tmp_path)
    assert rerun.returncode == 0, rerun.stdout + rerun.stderr
    assert "changed=0" in rerun.stdout, rerun.stdout
    assert {path: path.read_text() for path in data} == data
    assert {path: path.stat().st_mtime_ns for path in data} == written
    # Modes apply to the declared path, never to files inside a directory.
    assert (backing / ".local/state/app/data").stat().st_mode & 0o777 == 0o644


def test_unmanaged_home_paths_are_refused(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".local/state/app").mkdir(parents=True)
    (home / ".config.json").write_text("mine")

    refused = apply(tmp_path, mount_state="mounted")

    output = refused.stdout + refused.stderr
    assert refused.returncode != 0, output
    for name in (".local/state/app", ".config.json"):
        assert f"{home / name} exists and is not the managed bind mount path" in output
    assert (home / ".config.json").read_text() == "mine"
    assert not (tmp_path / "ephemeral").exists()


def test_check_mode_writes_nothing(tmp_path: Path) -> None:
    (tmp_path / "home").mkdir()

    checked = apply(tmp_path, "--check")

    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert list((tmp_path / "home").iterdir()) == []
    assert not (tmp_path / "ephemeral").exists()
