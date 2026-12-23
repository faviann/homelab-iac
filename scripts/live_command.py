"""The ./inspect.sh and ./recover.sh commands, and the parser ./run.sh shares."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Sequence
from typing import NoReturn

from scripts.live_execution import refuse, require_uv, run_live_playbook, vault_environment
from scripts.live_operations import OPERATIONS

# argparse's own messages can quote a rejected argument, which can hold a
# secret. These name only our options and placeholders.
SAFE_MESSAGE = re.compile(
    r"argument [-\w/, <>]+: (expected one argument|requires .+)"
    r"|(the following|one of the) arguments .+"
)


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        if not SAFE_MESSAGE.fullmatch(message):
            message = "unknown or misplaced argument"
        command, *operation = self.prog.split(" ", 1)
        prefix = ": ".join([command, *operation])
        refuse(2, f"{prefix}: {message}\nTry './{command} --help' for usage.")


def required_value(value: str) -> str:
    if not value or value.startswith("-"):
        raise argparse.ArgumentTypeError("requires a value")
    return value


def add_limit(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--limit", type=required_value, metavar="<targets>",
        help="select hosts with Ansible limit grammar",
    )


def routed_url(value: str) -> str:
    # The playbook receives the URLs comma-separated in one key=value argument.
    if not value.startswith("https://") or re.search(r"""[,\s'"\\{]""", value):
        raise argparse.ArgumentTypeError(
            "requires an https:// URL without commas, whitespace, quotes, backslashes, or braces"
        )
    return value


def command_parser(command: str) -> Parser:
    parser = Parser(
        prog=command, allow_abbrev=False,
        epilog=f"./{command} <operation> --help shows what an operation takes.",
    )
    parser.set_defaults(limit=None, urls=())
    operations = parser.add_subparsers(
        title="operations", dest="operation", metavar="<operation>", required=True
    )

    def add(name: str, description: str) -> argparse.ArgumentParser:
        return operations.add_parser(
            name, prog=f"{command} {name}", help=description, description=description,
            allow_abbrev=False,
        )

    for name, operation in OPERATIONS[command].items():
        subparser = add(name, operation.help)
        if operation.takes_limit:
            add_limit(subparser)
        if operation.takes_urls:
            subparser.add_argument("urls", nargs="+", type=routed_url, metavar="<https-url>")
    if command == "inspect.sh":
        shown = add(
            "vars", "show one host's merged variables masked, or the inventory graph"
        ).add_mutually_exclusive_group(required=True)
        shown.add_argument("host", nargs="?", type=required_value, metavar="<host>")
        shown.add_argument("--graph", action="store_true", help="show the inventory graph")
    return parser


def show_vars(host: str | None) -> int:
    """Read local inventory only, so without the lock and the wrapper marker."""
    require_uv("inspect.sh")
    if host:
        program, hidden = ["python", "-m", "scripts.masked_inventory", host], None
    else:
        program = ["ansible-inventory", "-i", "inventory/hosts.yml", "--graph"]
        hidden = subprocess.DEVNULL
    try:
        failed = subprocess.call(
            ["uv", "run", "--locked", *program],
            env=vault_environment(uses_vault=bool(host)),
            stderr=hidden,
        )
    except KeyboardInterrupt:
        return 130
    return 1 if failed else 0


def main(command: str, argv: Sequence[str]) -> int:
    options = command_parser(command).parse_args(argv)
    if options.operation == "vars":
        return show_vars(options.host)
    operation = OPERATIONS[command][options.operation]
    arguments = [
        *(("--limit", options.limit) if options.limit else ()),
        *operation.arguments,
        *(("-e", f"probe_urls={','.join(options.urls)}") if options.urls else ()),
        "-e", f"prerequisite_target_pattern={options.limit or operation.default_target}",
    ]
    return run_live_playbook(command, operation, arguments)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2:]))
