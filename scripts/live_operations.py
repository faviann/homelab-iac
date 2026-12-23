"""Every live operation of ./run.sh, ./inspect.sh, and ./recover.sh, one row each.

Standard library only: the commands read it on the system Python before uv runs.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LiveOperation:
    playbook: str
    lock_class: str  # a key of live_execution.LOCK_CLASSES
    # Unset, a playbook that reads the vault fails at once. An unset uses_ssh only
    # skips the fleet-key check, and nothing reports it.
    uses_vault: bool = False
    uses_ssh: bool = False
    collections: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    arguments: tuple[str, ...] = ()  # always passed to ansible-playbook
    # The hosts the prerequisite plays check when no limit names any.
    default_target: str = "localhost"
    takes_limit: bool = False
    takes_urls: bool = False
    help: str = ""


CONFIGURE_COLLECTIONS = (
    "ansible.posix",
    "community.docker",
    "community.library_inventory_filtering_v1",
    "community.proxmox",
)
CONFIGURE_ROLES = ("geerlingguy.docker",)

# Collections and roles are hand-maintained: when a live playbook starts
# consuming one, add it to that playbook's row in the same change. Nothing
# detects the omission, and an existing installation masks it. Never widen a
# row to a whole declaration file; a dependency one operation does not consume
# must never block it.
OPERATIONS: dict[str, dict[str, LiveOperation]] = {
    "run.sh": {
        "full": LiveOperation(
            "site.yml", "exclusive", uses_vault=True, uses_ssh=True,
            collections=CONFIGURE_COLLECTIONS, roles=CONFIGURE_ROLES,
            arguments=("-e", "proxmox_lifecycle_intent=full"),
        ),
        "provision": LiveOperation(
            "playbooks/provision-lxcs.yml", "exclusive", uses_vault=True, uses_ssh=True,
            collections=("community.proxmox",),
            arguments=("-e", "proxmox_lifecycle_intent=provision_only"),
        ),
        "configure": LiveOperation(
            "playbooks/configure-lxcs.yml", "exclusive", uses_vault=True, uses_ssh=True,
            collections=CONFIGURE_COLLECTIONS, roles=CONFIGURE_ROLES,
            arguments=("-e", "proxmox_lifecycle_intent=configure_only"),
        ),
    },
    "inspect.sh": {
        "credentials": LiveOperation(
            "playbooks/validate-credentials.yml", "shared", uses_vault=True,
            help="validate Proxmox API credentials and permissions",
        ),
        "connectivity": LiveOperation(
            "playbooks/lab-connectivity.yml", "shared", uses_ssh=True, takes_limit=True,
            help="check managed-LXC SSH connectivity",
        ),
        "containers": LiveOperation(
            "playbooks/proxmox_api_check.yml", "shared", uses_vault=True,
            help="list every LXC on the Proxmox node",
        ),
        "plan": LiveOperation(
            "playbooks/validate-infrastructure.yml", "shared", uses_vault=True, uses_ssh=True,
            collections=("community.proxmox",), arguments=("--check",), takes_limit=True,
            help="report lifecycle planning problems without execution",
        ),
        "probe": LiveOperation(
            "playbooks/service-probe.yml", "shared", takes_urls=True,
            help="GET routed service URLs as a user would, without following redirects; "
            "fails on no response or 4xx/5xx",
        ),
        "journey": LiveOperation(
            "playbooks/service-journey.yml", "shared", uses_vault=True, takes_urls=True,
            help="sign in to Authentik as verify-agent, then GET each URL in that session, "
            "following redirects; fails unless each ends on a 2xx outside the sign-in flow",
        ),
    },
    "recover.sh": {
        # Runs before Proxmox trusts the fleet key that the fleet lock needs.
        "proxmox-host-ssh": LiveOperation(
            "playbooks/enroll-proxmox-host-ssh.yml", "exclusive-local", uses_ssh=True,
            default_target="proxmox_api",
            help="enroll the fleet key on the Proxmox host",
        ),
        "ssh-keys": LiveOperation(
            "playbooks/add-ssh-keys-to-lxcs.yml", "exclusive", uses_ssh=True,
            default_target="lxcs", takes_limit=True,
            help="enroll the fleet key in existing LXCs",
        ),
    },
}
