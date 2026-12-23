"""sub2api keeps its rendered secrets file private."""

from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_env_file_is_declared_private() -> None:
    compose = yaml.safe_load((REPO_ROOT / "stacks/overmind/sub2api/compose.yaml").read_text())

    assert {"path": "./.env", "mode": "0600"} in compose["x-managed-files"]
