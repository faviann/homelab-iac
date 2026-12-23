"""The managed docker-agents stack differs between remote hosts and portal."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import yaml

from ansible_test_helper import ansible_playbook_command


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_each_host_kind_gets_its_own_docker_agents(tmp_path: Path) -> None:
    remote, portal = (tmp_path / host / "stacks/docker-agents" for host in ("remote", "portal"))
    # Left by a time when portal was configured like a remote host.
    portal.mkdir(parents=True)
    for stale in (".env", "compose.override.yaml"):
        (portal / stale).write_text("stale\n")

    inventory = tmp_path / "inventory.yml"
    inventory.write_text(yaml.safe_dump({"lxcs": {"hosts": {
        "remote": {"traefik_kop_enabled": True},
        "without_kop": {},
        "portal": {"portal_instance": True, "proxmox_lxc_overrides": {"hostname": "edge"}},
    }}}))
    shared = f"{tmp_path}/{{{{ inventory_hostname }}}}"
    playbook = tmp_path / "playbook.yml"
    playbook.write_text(yaml.safe_dump([{
        "hosts": "lxcs", "connection": "local", "gather_facts": False,
        "vars": {
            "docker_agents_enabled": True, "homepage_docker_proxy_port": 2375,
            "default_domain": "example.invalid", "lxc_dns_domain": "lan.invalid",
            "dockhand_hawser_token": "fleet$token", "dockhand_hawser_stacks_dir": "/dockhand",
            "lxc_docker_environment_internal": {
                "shared_mount_source": shared,
                "shared_owner": os.getuid(), "shared_group": os.getgid(),
                "docker_agents_stack_dir": f"{shared}/stacks/docker-agents",
                "dockhand_hawser_stacks_source_dir": f"{shared}/dockhand-stacks",
            },
        },
        "tasks": [{"ansible.builtin.include_role": {
            "name": "config/lxc_docker_environment", "tasks_from": "managed_assets",
        }}],
    }]))
    result = subprocess.run(
        ansible_playbook_command("-i", str(inventory), str(playbook), supplies_own_inventory=True),
        cwd=REPO_ROOT,
        env={**os.environ, "ANSIBLE_CACHE_PLUGIN_CONNECTION": str(tmp_path / "cache")},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    services = yaml.safe_load((remote / "compose.yml").read_text())["services"]
    assert services["hawser"]["ports"] == ["2376:2376"]
    assert {"AGENT_NAME=remote", "TOKEN=${TOKEN}"} <= set(services["hawser"]["environment"])
    # Compose interpolates .env, so a literal dollar sign must be doubled.
    assert (remote / ".env").read_text().splitlines() == [
        "REDISURL=edge.lan.invalid:6379", "DOMAIN=example.invalid", "TOKEN=fleet$$token",
    ]
    override = yaml.safe_load((remote / "compose.override.yaml").read_text())
    assert list(override["services"]) == ["traefik-kop"]
    assert (tmp_path / "remote/dockhand-stacks").is_dir()

    without_kop = tmp_path / "without_kop/stacks/docker-agents"
    assert (without_kop / ".env").read_text() == "TOKEN=fleet$$token\n"
    assert not (without_kop / "compose.override.yaml").exists()

    assert list(yaml.safe_load((portal / "compose.yml").read_text())["services"]) == [
        "docker-metadata-proxy",
    ]
    assert [path.name for path in portal.iterdir()] == ["compose.yml"]
    assert not (tmp_path / "portal/dockhand-stacks").exists()
