"""What the busy check probe answers, run directly against a mock docker."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest


PROBE = (
    Path(__file__).resolve().parents[2]
    / "playbooks/roles/config/lxc_busy_check/files/busy_check_probe.sh"
)
MOCK_DOCKER = """#!/bin/sh
case "$1 $*" in
  ps*) [ -z "$DOCKER_DOWN" ] || { echo "no daemon" >&2; exit 1; } ;;
esac
case "$1 $*" in
  ps*status=running*) echo "$RUNNING" ;;
  ps*) echo "$DEPLOYED" ;;
  exec*) shift 2; exec "$@" ;;
esac
"""


def probe(tmp_path: Path, *command: str, limit: str = "60", **state: str) -> str:
    docker = tmp_path / "docker"
    docker.write_text(MOCK_DOCKER)
    docker.chmod(0o755)
    env = {"DEPLOYED": "c1", "RUNNING": "c1", "DOCKER_DOWN": ""} | state
    result = subprocess.run(
        ["sh", "-c", PROBE.read_text(), "busy-check", "app", "worker", limit, *command],
        env=os.environ | env | {"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize(
    ("command", "state", "expected"),
    [
        (["true"], {}, "idle\n"),
        (["false"], {}, "busy\n"),
        (["sh", "-c", "echo broken >&2; exit 3"], {}, "check_failed\nexited 3: broken\n"),
        (["sleep", "30"], {"limit": "1"}, "check_failed\ntimed out after 1s\n"),
        (["true"], {"RUNNING": ""}, "check_failed\nservice not running\n"),
        (["true"], {"DEPLOYED": "", "RUNNING": ""}, "not_deployed\nnothing deployed\n"),
        (["true"], {"DOCKER_DOWN": "1"}, "check_failed\ndocker error: no daemon\n"),
    ],
    ids=["idle", "busy", "failed", "timeout", "stopped", "not-deployed", "docker-down"],
)
def test_probe_reports_each_outcome(
    tmp_path: Path, command: list[str], state: dict[str, str], expected: str
) -> None:
    assert probe(tmp_path, *command, **state) == expected
