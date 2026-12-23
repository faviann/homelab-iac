"""The grammar of ./vault.sh. Standard library only, so usage answers without uv."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[1]

USAGE = """\
Usage: ./vault.sh <operation>

Operations:
  configure  Create or update Proxmox API credentials
  edit       Edit the complete encrypted vault
  check      Verify the vault without disclosing its contents
  diff       Name the keys added, removed, or changed since a commit,
             without disclosing values:
               diff [<git-ref>]   (default HEAD)
  set        Transfer a UTF-8 text file into a top-level vault variable:
               set <key> --from-file <path> --create|--replace
                   [--strip-final-newline]
  unset      Remove one top-level vault variable:
               unset <key>
  merge      Resolve a conflicted vault by three-way merging top-level keys
             from git's conflict versions in the index
  rotate     Rotate the vault passphrase (interactive):
               rotate [--dry-run]
"""

UV_MISSING = """\
vault.sh: uv not found on PATH
uv is a machine prerequisite this repository does not install.
Install uv (https://docs.astral.sh/uv/getting-started/installation/), then retry."""


class Parser(argparse.ArgumentParser):
    def __init__(self, **options) -> None:
        super().__init__(allow_abbrev=False, **options)

    def format_help(self) -> str:
        return USAGE

    def error(self, message: str) -> NoReturn:
        # argparse's message can quote a secret typed as an argument.
        self.exit(2, USAGE)


class Once(argparse.Action):
    """A flag that is bad usage when it is repeated."""

    def __call__(self, parser, namespace, values, option_string=None) -> None:
        if getattr(namespace, self.dest) is not None:
            parser.error("repeated")
        setattr(namespace, self.dest, self.const)


def word(value: str) -> str:
    # After "--", argparse accepts a leading dash, which git would read as an option.
    if not value or value.startswith("-"):
        raise argparse.ArgumentTypeError("empty or starts with a dash")
    return value


def parse(arguments: Sequence[str]) -> argparse.Namespace:
    parser = Parser()
    operations = parser.add_subparsers(dest="operation", required=True)
    for name in ("configure", "edit", "check", "merge"):
        operations.add_parser(name)
    operations.add_parser("diff").add_argument("ref", nargs="?", type=word, default="HEAD")
    operations.add_parser("unset").add_argument("key", type=word)
    operations.add_parser("rotate").add_argument("--dry-run", action=Once, nargs=0, const=True)

    transfer = operations.add_parser("set")
    transfer.add_argument("key", type=word)
    transfer.add_argument("--from-file", required=True)
    transfer.add_argument("--strip-final-newline", action="store_true")
    mode = transfer.add_mutually_exclusive_group(required=True)
    mode.add_argument("--create", action=Once, nargs=0, const="create", dest="mode")
    mode.add_argument("--replace", action=Once, nargs=0, const="replace", dest="mode")
    return parser.parse_args(arguments)


def main() -> None:
    arguments = sys.argv[1:]
    parse(arguments)
    operations = str(ROOT / "scripts/vault_operations.py")
    # Otherwise Ansible reads an ansible.cfg from the caller's directory.
    os.environ["ANSIBLE_CONFIG"] = str(ROOT / "ansible.cfg")
    try:
        os.execvp("uv", ["uv", "run", "--locked", "--project", str(ROOT), "python", operations, *arguments])
    except FileNotFoundError:
        sys.exit(UV_MISSING)


if __name__ == "__main__":
    main()
