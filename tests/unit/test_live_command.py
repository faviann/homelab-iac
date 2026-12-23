"""What ./inspect.sh and ./recover.sh accept, and what each operation runs."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import live_command  # noqa: E402

SECRET = "PLACEHOLDER_SENSITIVE_VALUE_206"


class Launch:
    """Stands in for the live boundary and keeps what it was asked to run."""

    asked = None

    def __call__(self, command, operation, arguments) -> int:
        self.asked = (command, operation.playbook, operation.lock_class, operation.uses_vault)
        self.arguments = arguments
        return 0


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch) -> Launch:
    fake = Launch()
    monkeypatch.setattr(live_command, "run_live_playbook", fake)
    return fake


def exit_status(command: str, *arguments: str) -> int:
    try:
        return live_command.main(command, arguments)
    except SystemExit as stop:
        return stop.code


@pytest.mark.parametrize(
    ("line", "playbook", "lock_class", "uses_vault", "options", "target"),
    [
        ("inspect.sh credentials", "validate-credentials", "shared", True, [], "localhost"),
        ("inspect.sh connectivity", "lab-connectivity", "shared", False, [], "localhost"),
        ("inspect.sh connectivity --limit a,!b", "lab-connectivity", "shared", False,
         ["--limit", "a,!b"], "a,!b"),
        ("inspect.sh containers", "proxmox_api_check", "shared", True, [], "localhost"),
        ("inspect.sh plan", "validate-infrastructure", "shared", True, ["--check"], "localhost"),
        ("inspect.sh plan --limit a", "validate-infrastructure", "shared", True,
         ["--limit", "a", "--check"], "a"),
        ("inspect.sh probe https://a.example/health https://b.example/?q=1", "service-probe",
         "shared", False,
         ["-e", "probe_urls=https://a.example/health,https://b.example/?q=1"], "localhost"),
        ("inspect.sh journey https://a.example/", "service-journey", "shared", True,
         ["-e", "probe_urls=https://a.example/"], "localhost"),
        ("recover.sh ssh-keys", "add-ssh-keys-to-lxcs", "exclusive", False, [], "lxcs"),
        ("recover.sh ssh-keys --limit a", "add-ssh-keys-to-lxcs", "exclusive", False,
         ["--limit", "a"], "a"),
        ("recover.sh proxmox-host-ssh", "enroll-proxmox-host-ssh", "exclusive-local", False,
         [], "proxmox_api"),
    ],
)
def test_each_operation_runs_its_playbook(
    launch, line, playbook, lock_class, uses_vault, options, target
):
    command, *arguments = line.split()

    assert exit_status(command, *arguments) == 0
    assert launch.asked == (command, f"playbooks/{playbook}.yml", lock_class, uses_vault)
    assert launch.arguments == [*options, "-e", f"prerequisite_target_pattern={target}"]


@pytest.mark.parametrize("command", ["inspect.sh", "recover.sh"])
@pytest.mark.parametrize("arguments", [[], [""], [SECRET], [f"--{SECRET}"], ["--limit", SECRET]])
def test_a_command_needs_a_known_operation(launch, capfd, command, arguments):
    assert_refused(launch, capfd, command, arguments)


@pytest.mark.parametrize(
    "arguments",
    [
        ["credentials", "--limit", SECRET],
        ["containers", "--limit", SECRET],
        ["probe", "--limit", SECRET, "https://a.example/"],
        ["journey", "--limit", SECRET, "https://a.example/"],
        ["plan", SECRET],
        ["plan", "--check"],
        ["plan", "--lim", SECRET],
        ["plan", "--limit"],
        ["plan", "--limit", ""],
        ["plan", "--limit", f"-{SECRET}"],
        ["connectivity", f"https://{SECRET}/"],
        ["probe"],
        ["probe", SECRET],
        ["probe", f"http://{SECRET}/"],
        ["journey", "https://a.example/", f"http://{SECRET}/"],
        *(["probe", f"https://{SECRET}/{character}x"] for character in ", \t\n'\"\\{"),
        ["vars"],
        ["vars", ""],
        ["vars", f"--{SECRET}"],
        ["vars", SECRET, "extra"],
        ["vars", SECRET, "--graph"],
    ],
)
def test_invalid_inspect_usage(launch, capfd, arguments):
    assert_refused(launch, capfd, "inspect.sh", arguments)


def test_proxmox_enrollment_takes_no_limit(launch, capfd):
    assert_refused(launch, capfd, "recover.sh", ["proxmox-host-ssh", "--limit", SECRET])


def assert_refused(launch, capfd, command: str, arguments: list[str]) -> None:
    assert exit_status(command, *arguments) == 2
    assert not launch.asked
    output, errors = capfd.readouterr()
    assert output == ""
    assert errors.startswith(f"{command}: ")
    assert errors.endswith(f"\nTry './{command} --help' for usage.\n")
    assert SECRET not in errors


@pytest.mark.parametrize(
    ("line", "named"),
    [
        ("inspect.sh --help",
         ["credentials", "connectivity", "containers", "plan", "probe", "journey", "vars"]),
        ("inspect.sh plan --help", ["--limit <targets>"]),
        ("inspect.sh plan --limit a --help", ["--limit <targets>"]),
        ("inspect.sh journey --help", ["<https-url>"]),
        ("recover.sh --help", ["proxmox-host-ssh", "ssh-keys"]),
        ("recover.sh ssh-keys --help", ["--limit <targets>"]),
    ],
)
def test_help_names_what_a_command_takes(launch, capfd, line, named):
    assert exit_status(*line.split()) == 0
    assert not launch.asked
    help_text = capfd.readouterr().out
    assert all(name in help_text for name in named)
