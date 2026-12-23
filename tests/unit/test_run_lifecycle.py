"""What ./run.sh accepts, and what it hands to ansible-playbook."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from ansible.cli.playbook import PlaybookCLI

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import run_lifecycle  # noqa: E402

SECRET = "PLACEHOLDER_SENSITIVE_VALUE_206"
# What the wrapper owns: the playbook, target selection, lifecycle intent, and check mode.
PROTECTED = {
    "args", "subset", "inventory", "tags", "skip_tags", "check", "start_at_task", "step",
    "syntax", "listhosts", "listtags", "listtasks", "exits",
}


class Launch:
    """Stands in for the live boundary and keeps what it was asked to run."""

    def __init__(self) -> None:
        self.called = False
        self.deferral = ""
        self.status = 0

    def __call__(self, command, operation, arguments) -> int:
        self.called = True
        self.lock_class = operation.lock_class
        self.playbook = operation.playbook
        self.uses_vault = operation.uses_vault
        *self.arguments, self.deferral_argument = arguments
        self.deferral_file = Path(self.deferral_argument.removeprefix("lxc_busy_check_deferral_file="))
        if self.deferral:
            self.deferral_file.write_text(self.deferral, encoding="utf-8")
        return self.status


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch) -> Launch:
    fake = Launch()
    monkeypatch.setattr(run_lifecycle, "run_live_playbook", fake)
    monkeypatch.setattr(run_lifecycle, "hostname", lambda: "control-node")
    return fake


def exit_status(*arguments: str) -> int:
    try:
        return run_lifecycle.main(arguments)
    except SystemExit as stop:
        return stop.code


def owned(
    *, target="localhost", intent="full", skip_self="true",
    stack=('--extra-vars={"stack_filter":null}',), override="false",
) -> list[str]:
    return [
        "-e", f"prerequisite_target_pattern={target}",
        "-e", f"proxmox_lifecycle_intent={intent}",
        "-e", f"proxmox_skip_self={skip_self}",
        *stack,
        "-e", f"lxc_busy_check_override={override}",
        "-e",
    ]


HOSTS = "collie,portal,!workstation"


@pytest.mark.parametrize(
    ("arguments", "lock_class", "playbook", "expected"),
    [
        ([], "exclusive", "site.yml", owned()),
        (["full"], "exclusive", "site.yml", owned()),
        (["provision", "--limit", "collie"], "exclusive", "playbooks/provision-lxcs.yml",
         ["--limit", "collie", *owned(target="collie", intent="provision_only")]),
        (["configure"], "exclusive", "playbooks/configure-lxcs.yml",
         owned(intent="configure_only")),
        (["--limit", HOSTS], "exclusive", "site.yml", ["--limit", HOSTS, *owned(target=HOSTS)]),
        (["--check"], "shared", "site.yml", ["--check", *owned()]),
        (["--stack", "beets"], "exclusive", "site.yml",
         owned(stack=("-e", "stack_filter=beets"))),
        (["--include-controller", "--limit", "portal"], "exclusive", "site.yml",
         ["--limit", "control-node", *owned(target="control-node", skip_self="false")]),
        (["--interrupt-busy"], "exclusive", "site.yml", owned(override="true")),
        (["-vv"], "exclusive", "site.yml", ["-vv", *owned()]),
    ],
)
def test_each_option_reaches_the_playbook(launch, arguments, lock_class, playbook, expected):
    assert exit_status(*arguments) == 0
    assert (launch.lock_class, launch.playbook) == (lock_class, playbook)
    assert launch.uses_vault
    assert launch.arguments == expected


@pytest.mark.parametrize(
    "passthrough",
    [
        ["-Dv"],
        ["--diff", "-e", "broodling_initialize=true"],
        ["-eharmless=Ci/l/t"],
        ["--extra-vars", '{"harmless": true}'],
        ["-e", "@vaulted-vars.yml"],
        ["-e", "proxmox_lifecycle_intent=configure_only"],
        ["--private-key=/tmp/fixture-key", "--forks", "2"],
        ["-e", f"harmless={SECRET}"],
    ],
)
def test_passthrough_goes_unchanged_before_the_wrappers_own_values(launch, capfd, passthrough):
    assert exit_status("-v", "--", *passthrough) == 0
    assert launch.arguments == ["-v", *passthrough, *owned()]
    assert SECRET not in "".join(capfd.readouterr())


def test_passthrough_agrees_with_ansible_about_every_option_and_abbreviation(launch, capfd):
    cli = PlaybookCLI(["ansible-playbook"])
    cli.init_parser()

    def ansible_reads(arguments: list[str]) -> set[str]:
        """The settings Ansible would change, or nothing when it rejects the line."""
        try:
            parsed = vars(cli.parser.parse_args([*arguments, "site.yml"]))
        except SystemExit as stop:
            return {"exits"} if stop.code == 0 else set()
        return {name for name, value in parsed.items() if value != defaults[name]}

    defaults = vars(cli.parser.parse_args(["site.yml"]))
    spellings = {
        (option[:length], action.nargs == 0)
        for action in cli.parser._actions
        for option in action.option_strings
        for length in range(3 if option.startswith("--") else 2, len(option) + 1)
    }
    checked = 0
    for spelling, is_flag in sorted(spellings):
        arguments = [spelling] if is_flag else [spelling, "7"]
        changed = ansible_reads(arguments)
        if changed:
            checked += 1
            expected = 2 if changed & PROTECTED else 0
            assert exit_status("--", *arguments) == expected, (arguments, changed)
    assert checked > 150


@pytest.mark.parametrize(
    "arguments",
    [
        [f"unknown-{SECRET}"],
        [f"--unknown={SECRET}"],
        ["-e", f"proxmox_skip_self={SECRET}"],
        ["--tags", "provision"],
        ["--lim", "portal"],
        ["--limit"],
        ["--limit", ""],
        ["--limit", "--check"],
        ["--limit", "-1"],
        ["--limit", "-a b"],
        ["--limit=-x"],
        ["--stack"],
        ["--stack", ""],
        ["--include-controller", "--interrupt-busy"],
        ["--", "-e", "proxmox_skip_self=false"],
        ["--", '--extra-vars={"lxc_busy_check_override":true}'],
        ["--", f"-Dl{SECRET}"],
        ["--", f"-vt{SECRET}"],
        ["--", f"-Di/tmp/{SECRET}"],
        ["--", f"--start-a={SECRET}"],
        ["--", "-DC"],
        ["--", "-e"],
        ["--", f"other-{SECRET}.yml"],
        ["--check", "--", "other-playbook.yml"],
        ["--", "--", "-e", "harmless=true"],
        ["--", "-D", "--"],
    ],
)
def test_invalid_usage_exits_2_without_running_or_repeating_the_value(launch, capfd, arguments):
    assert exit_status(*arguments) == 2
    assert not launch.called
    output = "".join(capfd.readouterr())
    assert "run.sh: " in output
    assert SECRET not in output


def test_help_names_every_operation(launch, capfd):
    assert exit_status("--help") == 0
    help_text = capfd.readouterr().out
    assert all(operation in help_text for operation in ("full", "provision", "configure"))
    assert not launch.called


@pytest.mark.parametrize(
    ("deferral", "status", "expected"),
    [("", 0, 0), ("host/stack: busy\n", 0, 3), ("host/stack: busy\n", 1, 1)],
)
def test_a_successful_run_that_deferred_something_exits_3(
    launch, capfd, deferral, status, expected
):
    launch.deferral, launch.status = deferral, status

    assert exit_status() == expected
    reported = "Deferred by busy checks:\nhost/stack: busy\n" in capfd.readouterr().err
    assert reported == (expected == 3)
    assert not launch.deferral_file.exists()


def test_the_host_side_note_describes_only_a_run_that_started(launch, monkeypatch, capfd):
    assert exit_status("--include-controller") == 0
    assert "Left for a run from the other control node" in capfd.readouterr().err

    def refused(*_):
        raise SystemExit(3)

    monkeypatch.setattr(run_lifecycle, "run_live_playbook", refused)
    assert exit_status("--include-controller") == 3
    assert "Left for a run" not in capfd.readouterr().err
