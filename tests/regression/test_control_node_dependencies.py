from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import tomllib

import yaml

from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]
ANSIBLE_PLAYBOOK = ansible_playbook_command(supplies_own_inventory=True)


def run_playbook(
    playbook: Path,
    *,
    extra_vars: dict[str, object],
    env: dict[str, str],
    inventory: str = "localhost,",
) -> subprocess.CompletedProcess[str]:
    command = [
        *ANSIBLE_PLAYBOOK,
        "-i",
        inventory,
        "-c",
        "local",
        str(playbook),
        "-e",
        json.dumps(extra_vars),
    ]
    return subprocess.run(
        command,
        cwd=REPO_ROOT,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )


EXACT_VERSION = re.compile(r"\d+\.\d+\.\d+")
COMMIT_SOURCE = re.compile(r"git\+https://github\.com/[^,]+,[0-9a-f]{40}")


def test_dependency_manifests_pin_exact_versions() -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dependency_names = {
        re.split(r"[<>=!~]", dependency, maxsplit=1)[0]
        for dependency in project["project"]["dependencies"]
    }
    assert "ansible-core" in dependency_names
    assert "ansible" not in dependency_names

    for manifest, key in (
        ("collections/requirements.yml", "collections"),
        ("requirements/roles.yml", "roles"),
    ):
        entries = yaml.safe_load((REPO_ROOT / manifest).read_text(encoding="utf-8"))[key]
        assert entries, manifest
        for entry in entries:
            assert EXACT_VERSION.fullmatch(str(entry["version"])), (manifest, entry)
            assert COMMIT_SOURCE.fullmatch(entry["source"]), (manifest, entry)


def test_a_lifecycle_run_without_the_wrapper_marker_stops_before_any_other_task() -> None:
    result = run_playbook(
        REPO_ROOT / "site.yml",
        # A guest, so that the plays behind the prerequisites have a target.
        inventory="tests/regression/fixtures/controller_prerequisite_target_inventory.yml",
        # A run the marker does not stop must not reach the real Proxmox host.
        extra_vars={"proxmox_api_host": "proxmox.invalid"},
        env={"HOMELAB_IAC_LIFECYCLE_WRAPPER": ""},
    )
    output = result.stdout + result.stderr
    assert result.returncode == 2, output
    assert "Lifecycle runs must use ./run.sh" in output
    assert output.count("TASK [") == 1, output


def test_controller_prerequisites_accept_the_marker_and_reject_a_missing_virtualenv(
    tmp_path: Path,
) -> None:
    # The success path is owned by controller_prerequisite_fact_cache_launcher.py.
    missing_virtualenv = tmp_path / "missing-venv"
    result = run_playbook(
        REPO_ROOT / "playbooks" / "controller-prerequisites.yml",
        extra_vars={"control_node_uv_virtualenv": str(missing_virtualenv)},
        env={"HOMELAB_IAC_LIFECYCLE_WRAPPER": "1"},
    )
    output = result.stdout + result.stderr
    assert result.returncode == 2, output
    assert "Lifecycle runs must use ./run.sh" not in output
    assert str(missing_virtualenv) in output
