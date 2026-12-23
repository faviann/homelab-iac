from __future__ import annotations

from functools import cache
import os
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
CONTROLLER_LAYER = Path("playbooks/controller-prerequisites.yml")
PROXMOX_HOST_LAYER = Path("playbooks/proxmox-host-prerequisites.yml")
L3_CONSUMERS = {
    Path("site.yml"),
    Path("playbooks/add-ssh-keys-to-lxcs.yml"),
    Path("playbooks/configure-lxcs.yml"),
    Path("playbooks/lab-connectivity.yml"),
    Path("playbooks/lifecycle-lxcs.yml"),
    Path("playbooks/provision-lxcs.yml"),
    Path("playbooks/validate-infrastructure.yml"),
}
L1_ONLY_CONSUMERS = {
    # Enrollment establishes the trust the L3 layer verifies, so routing it
    # through L3 would make it require its own outcome.
    Path("playbooks/enroll-proxmox-host-ssh.yml"),
    Path("playbooks/proxmox_api_check.yml"),
    Path("playbooks/service-journey.yml"),
    Path("playbooks/service-probe.yml"),
    Path("playbooks/validate-credentials.yml"),
}


@cache
def plays(path: Path) -> list[dict[str, str]]:
    return yaml.safe_load((REPO_ROOT / path).read_text(encoding="utf-8"))


def imports(path: Path) -> list[Path | None]:
    """What each play of this playbook imports, or None for a play of its own."""
    return [
        Path(os.path.normpath(path.parent / play["ansible.builtin.import_playbook"]))
        if "ansible.builtin.import_playbook" in play
        else None
        for play in plays(path)
    ]


def imported(path: Path) -> set[Path]:
    """Every playbook this one imports, at any depth and position."""
    direct = {target for target in imports(path) if target}
    return direct.union(*map(imported, direct))


def openings(path: Path) -> list[Path]:
    """The imports that run before any play: the first one, its own first one, and so on."""
    first = imports(path)[0]
    return [first, *openings(first)] if first else []


def is_live(path: Path) -> bool:
    return any(
        play.get("hosts", "localhost") != "localhost"
        for playbook in {path} | imported(path)
        for play in plays(playbook)
    )


def test_every_live_playbook_starts_with_its_prerequisite_layer() -> None:
    entrypoints = {
        path.relative_to(REPO_ROOT)
        for pattern in ("*.yml", "playbooks/*.yml")
        for path in REPO_ROOT.glob(pattern)
    }
    live = {path for path in entrypoints if is_live(path)} - {CONTROLLER_LAYER}

    for path in live | L1_ONLY_CONSUMERS:
        assert CONTROLLER_LAYER in openings(path), f"{path} must start with L1"
    for path in L3_CONSUMERS:
        assert PROXMOX_HOST_LAYER in openings(path), f"{path} must start with L3"
    for path in L1_ONLY_CONSUMERS:
        assert PROXMOX_HOST_LAYER not in imported(path), f"{path} must remain L1-only"
