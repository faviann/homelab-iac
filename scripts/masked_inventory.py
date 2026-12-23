#!/usr/bin/env python3
"""Mask vault-derived inventory values while preserving diagnostic shape."""

from __future__ import annotations

import re
import subprocess
import sys

import yaml


_VISIBLE_WHITESPACE = {" ": "·", "\n": r"\n", "\t": r"\t"}
_LONG_MASK_RUN = re.compile(r"([a9])\1{16,}")


def mask_value(value: str) -> str:
    """Render a value without exposing its letters, digits, or whitespace."""
    masked_characters: list[str] = []
    for character in value:
        if character in _VISIBLE_WHITESPACE:
            masked_characters.append(_VISIBLE_WHITESPACE[character])
        elif character.isalpha():
            masked_characters.append("a")
        elif character.isdigit():
            masked_characters.append("9")
        else:
            masked_characters.append(character)
    masked = "".join(masked_characters)
    return _LONG_MASK_RUN.sub(
        lambda match: f"{match.group(1)}×{len(match.group())}",
        masked,
    )


def mask_inventory(inventory: dict[str, object]) -> dict[str, object]:
    """Mask vault-derived values in one merged-host inventory."""
    vault_values = tuple(
        str(value)
        for key, value in inventory.items()
        if key.startswith("vault_") and len(str(value)) >= 8
    )
    return {
        key: mask_value(str(value))
        if key.startswith("vault_") or any(secret in str(value) for secret in vault_values)
        else value
        for key, value in inventory.items()
    }


def main(host: str) -> int:
    """Print one host's complete masked variables, or nothing at all."""
    try:
        merged = subprocess.run(
            ["uv", "run", "--locked", "ansible-inventory", "-i", "inventory/hosts.yml",
             "-e", "@inventory/vault.yml", "--host", host, "--yaml"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
        ).stdout
        output = yaml.safe_dump(
            mask_inventory(yaml.safe_load(merged)), allow_unicode=True, sort_keys=False
        )
    # An error, a traceback, or an interrupt can quote an unmasked value.
    except BaseException:
        return 1
    print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
