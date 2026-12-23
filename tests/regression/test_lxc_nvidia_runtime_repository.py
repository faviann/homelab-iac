"""How the NVIDIA APT repository is published, and when the role refreshes APT."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]
ROLES = REPO_ROOT / "playbooks/roles"
SCRIPT = ROLES / "config/lxc_nvidia_runtime/files/publish_repository.sh"
PLAYBOOK = REPO_ROOT / "tests/regression/fixtures/lxc_nvidia_runtime_repository_test.yml"
DOWNLOAD = "echo 'deb https://nvidia.example/stable /'"
PUBLISHED = "deb [signed-by=/dev/null] https://nvidia.example/stable /\n"


def path_with(bin_dir: Path, **commands: str) -> dict[str, str]:
    bin_dir.mkdir(exist_ok=True)
    for name, script in commands.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{script}\n")
        (bin_dir / name).chmod(0o755)
    return os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}"}


def publish(repository: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", SCRIPT.read_text(), "publish-repository",
         "https://nvidia.example/list", "/dev/null", str(repository)],
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param({"curl": f"{DOWNLOAD}; exit 22"}, id="download-cut-short"),
        pytest.param({"curl": "exit 0"}, id="empty-download"),
        pytest.param({"curl": DOWNLOAD, "sed": f"{DOWNLOAD}; exit 23"}, id="transform-cut-short"),
    ],
)
def test_a_failure_publishes_nothing_and_a_retry_recovers(
    tmp_path: Path, failure: dict[str, str]
) -> None:
    apt = tmp_path / "apt"
    apt.mkdir()
    repository = apt / "nvidia.list"

    failed = publish(repository, path_with(tmp_path / "broken", **failure))
    assert failed.returncode != 0
    assert list(apt.iterdir()) == []

    retried = publish(repository, path_with(tmp_path / "bin", curl=DOWNLOAD))
    assert (retried.returncode, retried.stdout) == (0, "published\n"), retried.stderr
    assert list(apt.iterdir()) == [repository]
    assert repository.read_text() == PUBLISHED
    assert repository.stat().st_mode & 0o777 == 0o644


def test_an_identical_repository_is_not_rewritten(tmp_path: Path) -> None:
    apt = tmp_path / "apt"
    apt.mkdir()
    repository = apt / "nvidia.list"
    env = path_with(tmp_path / "bin", curl=DOWNLOAD)
    publish(repository, env)
    inode = repository.stat().st_ino

    rerun = publish(repository, env)

    assert (rerun.returncode, rerun.stdout) == (0, ""), rerun.stderr
    assert repository.stat().st_ino == inode
    assert list(apt.iterdir()) == [repository]


def test_only_publishing_refreshes_the_apt_cache_before_the_toolkit_install(tmp_path: Path) -> None:
    # An empty role stands in for the dependency that installs Docker.
    (tmp_path / "roles/config/lxc_docker_runtime").mkdir(parents=True)
    (tmp_path / "status").write_text(
        "Package: gpg\nStatus: install ok installed\nVersion: 1\nArchitecture: all\n"
        "Maintainer: fixture\nDescription: fixture\n"
    )
    for host in ("unpublished", "published"):
        root = tmp_path / host
        for directory in ("lists/partial", "archives/partial"):
            (root / directory).mkdir(parents=True)
        # APT itself records each cache refresh, with the repository it finds.
        (root / "apt.conf").write_text(
            f"""
            Dir::Etc::sourcelist "/dev/null";
            Dir::Etc::sourceparts "/dev/null";
            Dir::State "{root}";
            Dir::State::status "{tmp_path}/status";
            Dir::Cache "{root}";
            APT::Update::Pre-Invoke {{ "(cat {root}/nvidia.list || echo none) >> {root}/refreshes"; }};
            """
        )
    env = path_with(tmp_path / "bin", curl=DOWNLOAD)
    publish(tmp_path / "published/nvidia.list", env)

    result = subprocess.run(
        [*ansible_playbook_command(), "-i", "unpublished,published",
         "-e", f"temp_root={tmp_path}", str(PLAYBOOK)],
        cwd=REPO_ROOT,
        # A host variable that shares a name with the script's own must not reach it.
        env=env | {"ANSIBLE_ROLES_PATH": f"{tmp_path}/roles:{ROLES}", "repo": "/nonexistent"},
        capture_output=True,
        text=True,
    )

    assert "No package matching 'nvidia-container-toolkit'" in result.stdout, result.stdout
    # The role opens with a refresh of its own; publishing adds the second one.
    assert (tmp_path / "unpublished/refreshes").read_text() == f"none\n{PUBLISHED}"
    assert (tmp_path / "published/refreshes").read_text() == PUBLISHED
