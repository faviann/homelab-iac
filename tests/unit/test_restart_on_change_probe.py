"""Which services the restart probe reports, run directly against a mock docker."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest


PROBE = (
    Path(__file__).resolve().parents[2]
    / "playbooks/roles/config/lxc_stack_sync/files/restart_on_change_probe.sh"
)
STARTED = 1_000_000_000
SYNCED = ("compose.yaml", "config.yaml", "conf.d/router.yml", "settings/worker.ini")
MOCK_DOCKER = """#!/bin/sh
case "$1" in
  compose) printf 'app\\nworker\\n' ;;
  ps) cut -d' ' -f1 "$CONTAINERS" ;;
  inspect) cat "$CONTAINERS" ;;
esac
"""


def probe(tmp_path: Path, *changed: str, running: bool = True) -> list[str]:
    stack = tmp_path / "conf/myapp"
    for name in SYNCED:
        path = stack / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        age = 60 if name in changed else -60
        os.utime(path, (STARTED + age, STARTED + age))
    # Docker reports bind sources under another path to the same files.
    (tmp_path / "shared").symlink_to(tmp_path / "conf")
    mounts = tmp_path / "shared/myapp"
    started = "2001-09-09T01:46:40Z"
    containers = tmp_path / "containers"
    containers.write_text(
        f"app {started} {mounts}/config.yaml {mounts}/conf.d\n"
        f"worker {started} {mounts}/settings\n"
        # Left behind by a service no longer in the Compose file.
        f"old {started} {mounts}/config.yaml\n"
        if running
        else ""
    )
    docker = tmp_path / "docker"
    docker.write_text(MOCK_DOCKER)
    docker.chmod(0o755)
    result = subprocess.run(
        ["sh", "-c", PROBE.read_text(), "restart-on-change", "myapp",
         *(f"={name}" for name in SYNCED), "worker=settings/worker.ini"],
        cwd=stack,
        env=os.environ | {"PATH": f"{tmp_path}:{os.environ['PATH']}", "CONTAINERS": str(containers)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return sorted(result.stdout.splitlines())


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ((), []),
        (("config.yaml",), ["app config.yaml"]),
        (("settings/worker.ini",), ["worker settings/worker.ini"]),
        # A directory mount shows the new file already, and nothing declares it.
        (("conf.d/router.yml",), []),
        (("config.yaml", "settings/worker.ini"), ["app config.yaml", "worker settings/worker.ini"]),
    ],
)
def test_only_services_with_a_newer_tracked_file_are_reported(
    tmp_path: Path, changed: tuple[str, ...], expected: list[str]
) -> None:
    assert probe(tmp_path, *changed) == expected


def test_a_stack_without_containers_reports_nothing(tmp_path: Path) -> None:
    assert probe(tmp_path, "config.yaml", running=False) == []
