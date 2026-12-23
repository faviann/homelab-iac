"""Stack sync run whole: what a deploy leaves on disk, tells Docker, and reports."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess

import pytest
import yaml

from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]
MOCK_DOCKER = """#!/bin/sh
# A project runs when its start time is recorded in $DOCKER_STATE/<project>.
printf '%s | %s\\n' "${PWD##*/}" "$*" >> "$DOCKER_STATE.log"
project=$3
case "$*" in
  "compose -p myapp config --services") printf 'app\\nworker\\n' ;;
  "compose -p komf config --services") echo komf ;;
  "compose -p "*" up -d")
    if [ -e "$DOCKER_STATE/$project" ]; then echo Running >&2; else
      date -u +%Y-%m-%dT%H:%M:%S.%NZ > "$DOCKER_STATE/$project"; echo Started >&2
    fi ;;
  "compose -p "*" up -d --force-recreate --no-deps "*)
    date -u +%Y-%m-%dT%H:%M:%S.%NZ > "$DOCKER_STATE/$project" ;;
  "ps "*) for file in "$DOCKER_STATE"/*; do
      case "$*" in *"compose.project=${file##*/} "*) echo "${file##*/}" ;; esac
    done ;;
  "inspect "*" myapp")
    echo "app $(cat "$DOCKER_STATE/myapp")"
    echo "worker $(cat "$DOCKER_STATE/myapp") $DEPLOYED/myapp/config.ini" ;;
  "inspect "*" komf") echo "komf $(cat "$DOCKER_STATE/komf")" ;;
  "network create proxy")
    mkdir "$DOCKER_STATE.proxy" 2>/dev/null || { echo "network already exists" >&2; exit 1; } ;;
  "image prune -af") echo "Total reclaimed space: 0B" ;;
esac
"""
KOMF_COMPOSE = """# {{ stack_name }} for {{ stack_vars.user }}
services: {komf: {image: example.invalid/komf}}
x-prereq-dirs: [./data/uploads, ./data/downloads, ./data/cache]
x-managed-files:
  - {path: ./agent-keys.yaml, mode: "0600"}
  - {path: ./config.conf, mode: "0755"}
  - {path: ./data/certs/absent.json, mode: "0600"}
  - {path: ./data/existing.json, mode: "0600"}
"""
MYAPP_COMPOSE = """x-restart-on-change: {app: [./config.ini]}
services: {app: {image: myapp}, worker: {image: worker}}
"""


def write(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content)


def mode(path: Path) -> int:
    return path.stat().st_mode & 0o7777


def snapshot(root: Path) -> dict[str, tuple[int, str | None]]:
    return {
        str(path.relative_to(root)): (
            mode(path), path.read_text() if path.is_file() else None,
        )
        for path in root.rglob("*")
    }


class Host:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.source = root / "stacks/host"
        self.shared = root / "shared"
        self.stacks = self.shared / "stacks"
        self.docker = root / "docker-state"
        for directory in (self.source, self.stacks, self.docker, root / "bin"):
            directory.mkdir(parents=True)
        (root / "bin/docker").write_text(MOCK_DOCKER)
        (root / "bin/docker").chmod(0o755)

    def docker_calls(self) -> list[str]:
        log = Path(f"{self.docker}.log")
        calls = log.read_text().splitlines() if log.exists() else []
        log.unlink(missing_ok=True)
        return calls

    def sync(self, *arguments: str) -> tuple[subprocess.CompletedProcess[str], dict]:
        report = self.root / "report.json"
        report.unlink(missing_ok=True)
        ids = {"uid": os.getuid(), "gid": os.getgid()}
        playbook = self.root / "playbook.yml"
        playbook.write_text(yaml.safe_dump([{
            "hosts": "localhost", "connection": "local",
            "environment": {
                "PATH": f"{self.root}/bin:{os.environ['PATH']}",
                "DOCKER_STATE": str(self.docker), "DEPLOYED": str(self.stacks),
                # A host may set variables that the restart probe also uses.
                "project": "other", "service": "other", "source": "/other",
            },
            "vars": {
                "lxc_docker_environment_internal": {
                    "stacks_source": str(self.source),
                    "shared_mount_source": str(self.shared),
                    "root_docker_conf_path": str(self.shared),
                    "stale_stack_quarantine_root": str(self.shared / "stale-stacks"),
                    "external_networks": ["proxy"],
                    "path_ownership_overrides": [{
                        "path": str(self.stacks / "komf/data/cache"),
                        "owner": ids["uid"], "group": ids["gid"],
                    }],
                    "shared_owner": ids["uid"], "shared_group": ids["gid"],
                    "docker_uid": ids["uid"], "docker_gid": ids["gid"],
                },
                "lxc_docker_env_stack_vars": {"komf": {"user": "komf-user", "password": "pa$$"}},
            },
            "roles": ["config/lxc_stack_sync"],
            "tasks": [{"check_mode": False, "ansible.builtin.copy": {
                "content": "{{ lxc_docker_env_deployment_report | to_json }}", "dest": str(report),
            }}],
        }]))
        result = subprocess.run(
            ansible_playbook_command(str(playbook), *arguments),
            cwd=REPO_ROOT,
            env={**os.environ, "ANSIBLE_CACHE_PLUGIN_CONNECTION": str(self.root / "cache")},
            capture_output=True,
            text=True,
        )
        published = json.loads(report.read_text()) if report.exists() else {}
        for value in published.values():
            if isinstance(value, list):
                value.sort(key=str)
        return result, published


def changed_items(output: str) -> set[str]:
    return set(re.findall(r"^changed: .* => \(item=(.*?)\)", output, re.M))


def test_reject_then_check_then_apply_then_apply_again(tmp_path: Path) -> None:
    host = Host(tmp_path)
    komf = host.stacks / "komf"
    write(host.source, {
        "komf/compose.yaml.j2": KOMF_COMPOSE,
        "komf/.env.j2": "PASSWORD={{ stack_vars.password | compose_env }}\n",
        "komf/.env": "the template wins\n",
        "komf/agent-keys.yaml.j2": "agent: {{ stack_name }}\n",
        "komf/config.conf": "static",
        "komf/app/scripts/undeclared.conf": "undeclared",
        "komf/README.md": "repo only",
        "komf/docs/operator.md": "repo only",
        "myapp/compose.yaml": MYAPP_COMPOSE,
        "myapp/config.ini": "new",
        "myapp/__pycache__/app.pyc": "ignored",
        ".parked/compose.yaml": "services: {}\n",
    })
    (host.source / "komf/app/scripts/undeclared.conf").chmod(0o600)
    subprocess.run(["git", "init", "-q", str(tmp_path / "stacks")], check=True)
    write(tmp_path / "stacks", {".gitignore": "__pycache__/\n"})
    # myapp has run since before its config changed. komf has data but no files yet.
    write(host.stacks, {
        "myapp/compose.yaml": MYAPP_COMPOSE,
        "myapp/config.ini": "old",
        "komf/data/existing.json": "operator data",
        "komf/data/uploads": "a file where a directory is declared",
    })
    (host.docker / "myapp").write_text("2000-01-01T00:00:00Z\n")

    before = snapshot(host.shared)
    result, report = host.sync()
    assert result.returncode != 0
    assert f"Stack prerequisite path is not a directory: {komf}/data/uploads" in result.stdout
    assert snapshot(host.shared) == before
    assert host.docker_calls() == []

    (komf / "data/uploads").unlink()
    (komf / "data/uploads").mkdir()
    (komf / "data/uploads").chmod(0o700)
    write(host.stacks, {"stale-app/compose.yaml": "services: {old: {image: old}}\n"})

    before = snapshot(host.shared)
    result, report = host.sync("--check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert snapshot(host.shared) == before
    assert host.docker_calls() == []
    assert report == {
        "changed": True, "discovered_stacks": ["komf", "myapp"], "quarantined_stacks": [],
        "skipped_stacks": ["myapp", "stale-app"], "recreated_services": [],
    }
    # Existing uploads/ is not listed. The labels of rendered files are censored.
    assert changed_items(result.stdout) - {"(censored due to no_log"} == {
        "myapp", "myapp/compose.yaml", "myapp/config.ini",
        "komf", "komf/app", "komf/app/scripts", "komf/app/scripts/undeclared.conf", "komf/config.conf",
        *(f"{komf}{path}" for path in (
            "", "/data", "/data/cache", "/data/certs", "/data/certs/absent.json",
            "/data/downloads", "/data/existing.json",
        )),
    }

    result, report = host.sync()
    assert result.returncode == 0, result.stdout + result.stderr
    assert report == {
        "changed": True, "discovered_stacks": ["komf", "myapp"], "quarantined_stacks": ["stale-app"],
        "skipped_stacks": [],
        "recreated_services": [
            {"stack": "myapp", "service": service, "files": ["config.ini"]}
            for service in ("app", "worker")
        ],
    }
    assert snapshot(komf) == {
        ".env": (0o644, "PASSWORD=pa$$$$\n"),
        "agent-keys.yaml": (0o600, "agent: komf\n"),
        "app": (0o755, None),
        "app/scripts": (0o755, None),
        "app/scripts/undeclared.conf": (0o644, "undeclared"),
        "compose.yaml": (0o644, "# komf for komf-user\n" + KOMF_COMPOSE.split("\n", 1)[1]),
        "config.conf": (0o755, "static"),
        "data": (0o755, None),
        "data/cache": (mode(komf / "data/cache"), None),
        "data/certs": (0o755, None),
        "data/certs/absent.json": (0o600, ""),
        "data/downloads": (0o755, None),
        "data/existing.json": (0o600, "operator data"),
        "data/uploads": (0o700, None),
    }
    assert snapshot(host.stacks / "myapp") == {
        "compose.yaml": (0o644, MYAPP_COMPOSE), "config.ini": (0o644, "new"),
    }
    assert {path.name for path in host.stacks.iterdir()} == {"komf", "myapp"}
    [quarantined] = (host.shared / "stale-stacks").iterdir()
    assert re.fullmatch(r"stale-app-\d{8}T\d{6}", quarantined.name)
    assert (quarantined / "compose.yaml").read_text() == "services: {old: {image: old}}\n"
    calls = host.docker_calls()
    assert any(call.endswith("| network create proxy") for call in calls)
    assert calls[0] == "stale-app | compose -p stale-app down --remove-orphans"
    assert sorted(call for call in calls[1:] if " up " in call or " down " in call) == [
        "komf | compose -p komf up -d",
        "myapp | compose -p myapp up -d",
        "myapp | compose -p myapp up -d --force-recreate --no-deps app",
        "myapp | compose -p myapp up -d --force-recreate --no-deps worker",
    ]

    before = snapshot(host.shared)
    result, report = host.sync()
    assert result.returncode == 0, result.stdout + result.stderr
    assert report == {
        "changed": False, "discovered_stacks": ["komf", "myapp"], "quarantined_stacks": [],
        "skipped_stacks": [], "recreated_services": [],
    }
    assert snapshot(host.shared) == before
    assert not [call for call in host.docker_calls() if "down" in call or "--force-recreate" in call]


@pytest.mark.parametrize("unreadable", ["myapp/config.ini", "myapp", "."])
def test_a_source_that_cannot_be_read_in_full_stops_the_run(tmp_path: Path, unreadable: str) -> None:
    host = Host(tmp_path)
    write(host.source, {"myapp/compose.yaml": "services: {}\n", "myapp/config.ini": "new"})
    path = host.source / unreadable
    usual_mode = mode(path)
    path.chmod(0)
    try:
        assert_refused_untouched(host, path)
    finally:
        path.chmod(usual_mode)


def test_a_source_that_is_not_a_folder_stops_the_run(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.source.rmdir()
    host.source.write_text("")
    assert_refused_untouched(host, host.source)


def assert_refused_untouched(host: Host, path: Path) -> None:
    # retired/ is really gone from the source, so any run that goes on moves it.
    write(host.stacks, {f"{stack}/compose.yaml": "services: {}\n" for stack in ("myapp", "retired")})
    before = snapshot(host.shared)
    result, _ = host.sync()
    assert snapshot(host.shared) == before
    assert host.docker_calls() == []
    assert result.returncode != 0
    assert "cannot be read in full" in result.stdout
    assert str(path) in result.stdout
