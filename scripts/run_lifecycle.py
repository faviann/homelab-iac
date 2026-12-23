"""The ./run.sh command: full and sliced LXC lifecycle runs."""

from __future__ import annotations

import argparse
import re
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from scripts.live_execution import hostname, refuse, run_live_playbook

# operation: (playbook, proxmox_lifecycle_intent)
OPERATIONS = {
    "full": ("site.yml", "full"),
    "provision": ("playbooks/provision-lxcs.yml", "provision_only"),
    "configure": ("playbooks/configure-lxcs.yml", "configure_only"),
}
# The ansible-playbook options that may follow `--`. Any option missing here is
# refused, so target selection, lifecycle intent, and check mode stay with the
# wrapper. Ansible parses with argparse too, so both read a line the same way.
PASSTHROUGH_VALUE_OPTIONS = (
    ("-e", "--extra-vars"),
    ("-f", "--forks"),
    ("-M", "--module-path"),
    ("-u", "--user"),
    ("-c", "--connection"),
    ("-T", "--timeout"),
    ("--private-key", "--key-file"),
    ("--ssh-common-args",),
    ("--sftp-extra-args",),
    ("--scp-extra-args",),
    ("--ssh-extra-args",),
    ("--connection-password-file", "--conn-pass-file"),
    ("--become-method",),
    ("--become-user",),
    ("--become-password-file", "--become-pass-file"),
    ("--vault-id",),
    ("--vault-password-file", "--vault-pass-file"),
)
PASSTHROUGH_FLAGS = (
    ("-v", "--verbose"),
    ("-D", "--diff"),
    ("-b", "--become"),
    ("-k", "--ask-pass"),
    ("-K", "--ask-become-pass"),
    ("-J", "--ask-vault-password", "--ask-vault-pass"),
    ("--force-handlers",),
    ("--flush-cache",),
)
WRAPPER_OWNED_VARIABLES = ("proxmox_skip_self", "lxc_busy_check_override")


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse quotes the rejected argument, which can hold a secret.
        if not re.fullmatch(r"argument [-\w/, ]+: (expected one argument|requires a value)", message):
            message = "unknown or misplaced argument"
        refuse(2, f"{self.prog}: {message}\nTry './run.sh --help' for usage.")


def required_value(value: str) -> str:
    if not value or value.startswith("-"):
        raise argparse.ArgumentTypeError("requires a value")
    return value


def command_parser() -> Parser:
    parser = Parser(
        prog="run.sh",
        usage="./run.sh [full|provision|configure] [options] [-- ansible-arguments]",
        allow_abbrev=False,
    )
    parser.add_argument(
        "operation", nargs="?", choices=OPERATIONS, default="full",
        help="full lifecycle (default), provision only, or configure only",
    )
    parser.add_argument(
        "--limit", type=required_value, metavar="<targets>",
        help="select hosts with Ansible limit grammar",
    )
    parser.add_argument("--check", action="store_true", help="run in check mode")
    parser.add_argument(
        "--stack", type=required_value, metavar="<name>", help="configure only the named stack"
    )
    parser.add_argument(
        "--include-controller", action="store_true",
        help="target this host, the control node (replaces --limit)",
    )
    parser.add_argument(
        "--interrupt-busy", action="store_true",
        help="interrupt stacks and hosts whose busy check reports busy",
    )
    parser.add_argument(
        "-v", dest="verbosity", action="count", default=0,
        help="set Ansible verbosity: -v, -vv, or -vvv",
    )
    return parser


def passthrough_parser() -> Parser:
    parser = Parser(prog="run.sh: after --", add_help=False)
    for names in PASSTHROUGH_VALUE_OPTIONS:
        parser.add_argument(*names)
    for names in PASSTHROUGH_FLAGS:
        parser.add_argument(*names, action="store_true")
    return parser


def check_passthrough(passthrough: Sequence[str]) -> None:
    passthrough_parser().parse_args(passthrough)
    # The wrapper's own values come later and win, so this is a mistake to report.
    if any(name in argument for argument in passthrough for name in WRAPPER_OWNED_VARIABLES):
        refuse(2, f"run.sh: passthrough cannot set {' or '.join(WRAPPER_OWNED_VARIABLES)}")


def playbook_arguments(
    options: argparse.Namespace, passthrough: Sequence[str], deferral_file: str
) -> list[str]:
    limit = hostname() if options.include_controller else options.limit
    arguments = ["-" + "v" * options.verbosity] if options.verbosity else []
    arguments += passthrough
    if limit:
        arguments += ["--limit", limit]
    if options.check:
        arguments.append("--check")
    # After passthrough, so these win over any passthrough -e.
    arguments += [
        "-e", f"prerequisite_target_pattern={limit or 'localhost'}",
        "-e", f"proxmox_lifecycle_intent={OPERATIONS[options.operation][1]}",
        "-e", f"proxmox_skip_self={str(not options.include_controller).lower()}",
    ]
    if options.stack:
        arguments += ["-e", f"stack_filter={options.stack}"]
    else:
        arguments.append('--extra-vars={"stack_filter":null}')
    arguments += [
        "-e", f"lxc_busy_check_override={str(options.interrupt_busy).lower()}",
        "-e", f"lxc_busy_check_deferral_file={deferral_file}",
    ]
    return arguments


def main(argv: Sequence[str]) -> int:
    split = argv.index("--") if "--" in argv else len(argv)
    options = command_parser().parse_args(argv[:split])
    passthrough = argv[split + 1 :]
    if options.include_controller and options.interrupt_busy:
        refuse(
            2,
            "run.sh: --interrupt-busy cannot target this host: "
            "interrupting runs must come from the other control node",
        )
    check_passthrough(passthrough)

    with tempfile.TemporaryDirectory(prefix="homelab-run-") as temporary:
        # The playbook writes one line here per busy-check deferral.
        deferral_file = Path(temporary) / "deferrals"
        deferral_file.touch()
        status = run_live_playbook(
            "run.sh",
            "shared" if options.check else "exclusive",
            OPERATIONS[options.operation][0],
            playbook_arguments(options, passthrough, str(deferral_file)),
        )
        deferrals = deferral_file.read_text(encoding="utf-8")
    if status:
        return status
    if options.include_controller:
        print(
            "Left for a run from the other control node: this host's host-side "
            "reconciliation, package upgrade, runtime configuration, and reboot.",
            file=sys.stderr,
        )
    if deferrals:
        refuse(3, f"Deferred by busy checks:\n{deferrals.rstrip()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
