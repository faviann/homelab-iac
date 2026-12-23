#!/usr/bin/env python3
"""Mask vault-derived inventory values while preserving diagnostic shape."""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Iterator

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


def rendered(value: object) -> Iterator[str]:
    """The value and every value nested in it, because rendering a mapping or a
    sequence escapes the newlines inside."""
    yield str(value)
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        for nested in value:
            yield from rendered(nested)


def mask_inventory(inventory: dict[str, object]) -> dict[str, object]:
    """Mask vault-derived values in one merged-host inventory."""
    vault_values = {
        secret
        for key, value in inventory.items()
        if key.startswith("vault_")
        for secret in rendered(value)
        if len(secret) >= 8
    }
    return {
        key: mask_value(str(value))
        if key.startswith("vault_")
        or any(secret in text for text in rendered(value) for secret in vault_values)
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
        with open(1, "w", encoding="utf-8", closefd=False) as stdout:
            stdout.write(output)
    # An error, a traceback, or an interrupt can quote an unmasked value.
    except BaseException:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
