"""What ./inspect.sh vars prints: masked values, the graph, or nothing (ADR-0010)."""

from __future__ import annotations

import os
import string
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts import live_command, live_execution, masked_inventory  # noqa: E402

SECRET = "SeCrEt42"
GRAPH = "@all:\n  |--@lxcs:\n  |  |--fixture_host\n"
# Prints $OUTPUT and a warning that quotes a secret, then ends as $ENDING says.
# With $PYTHON set it runs a Python program for real, as uv would.
FAKE_UV = f"""#!/bin/bash
[[ -n $PYTHON && $3 == python ]] && exec "$PYTHON" "${{@:4}}"
echo "$*" >"$RECORD"
echo "${{ANSIBLE_VAULT_PASSWORD_FILE-none}} ${{ANSIBLE_VAULT_IDENTITY_LIST-none}}" >>"$RECORD"
printf %s "$OUTPUT"
echo "warning about {SECRET}" >&2
eval "$ENDING"
"""
INVENTORY_COMMAND = (
    "run --locked ansible-inventory -i inventory/hosts.yml "
    "-e @inventory/vault.yml --host fixture_host --yaml"
)


class Uv:
    def __init__(self, directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.record = directory / "record"
        self.setenv = monkeypatch.setenv
        (directory / "uv").write_text(FAKE_UV, encoding="utf-8")
        (directory / "uv").chmod(0o755)
        monkeypatch.setenv("PATH", f"{directory}:{os.environ['PATH']}")
        monkeypatch.setenv("RECORD", str(self.record))

    def prints(self, output: str, ending: str = "exit 0") -> None:
        self.setenv("OUTPUT", output)
        self.setenv("ENDING", ending)

    def asked(self) -> list[str]:
        return self.record.read_text(encoding="utf-8").splitlines()


@pytest.fixture
def uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Uv:
    return Uv(tmp_path, monkeypatch)


def test_mask_value_preserves_diagnostic_shape_without_case() -> None:
    assert masked_inventory.mask_value('AbZ09$/,_" \n\t') == 'aaa99$/,_"·\\n\\t'


def test_mask_value_shortens_a_long_run_but_keeps_its_length() -> None:
    masked = masked_inventory.mask_value("Z" * 40)

    assert len(masked) < 40
    assert "40" in masked
    assert set(masked) & set(string.ascii_letters) <= {"a"}


def test_vault_example_keys_have_the_required_prefix() -> None:
    vault_example = yaml.safe_load(
        (REPO_ROOT / "inventory/vault.yml.example").read_text(
            encoding="utf-8"
        )
    )

    assert vault_example
    assert all(key.startswith("vault_") for key in vault_example)


def test_every_vault_derived_value_is_masked_whole(uv: Uv, capfd) -> None:
    uv.prints(f"""---
ordinary_value: visible
vault_feature_enabled: "true"
vault_primary_secret: {SECRET}
derived_header: Bearer {SECRET}
vault_numeric_secret: 12345678
derived_numeric_value: token=12345678
derived_mapping:
  authorization: Bearer {SECRET}
  mode: fixture
derived_sequence:
  - prefix
  - {SECRET}
  - 7
vault_short_value: Abc1234
derived_short_value: prefix-Abc1234
vault_key: "Line One 42\\nLine Two\\n"
derived_key_in_a_mapping:
  key: "Line One 42\\nLine Two\\n"
vault_list:
  - ListItem42
derived_from_a_list_item: token=ListItem42
""")

    assert masked_inventory.main("fixture_host") == 0
    output, errors = capfd.readouterr()
    assert yaml.safe_load(output) == {
        "ordinary_value": "visible",
        "vault_feature_enabled": "aaaa",
        "vault_primary_secret": "aaaaaa99",
        "derived_header": "aaaaaa·aaaaaa99",
        "vault_numeric_secret": "99999999",
        "derived_numeric_value": "aaaaa=99999999",
        "derived_mapping": "{'aaaaaaaaaaaaa':·'aaaaaa·aaaaaa99',·'aaaa':·'aaaaaaa'}",
        "derived_sequence": "['aaaaaa',·'aaaaaa99',·9]",
        # A vault value under 8 characters is not looked for in other values.
        "vault_short_value": "aaa9999",
        "derived_short_value": "prefix-Abc1234",
        "vault_key": r"aaaa·aaa·99\naaaa·aaa\n",
        "derived_key_in_a_mapping": r"{'aaa':·'aaaa·aaa·99\aaaaa·aaa\a'}",
        "vault_list": "['aaaaaaaa99']",
        "derived_from_a_list_item": "aaaaa=aaaaaaaa99",
    }
    assert errors == ""
    assert uv.asked()[0] == INVENTORY_COMMAND


@pytest.mark.parametrize(
    ("output", "ending"),
    [
        pytest.param(f"derived: {SECRET}\n", "exit 23", id="partial-output"),
        pytest.param("", "exit 0", id="no-output"),
        pytest.param(f"derived: !{SECRET} x\n", "exit 0", id="error-quoting-a-value"),
        pytest.param(f"derived: [{SECRET}\n", "exit 0", id="invalid-yaml"),
        pytest.param(f"- {SECRET}\n", "exit 0", id="not-a-mapping"),
        pytest.param(f"derived: {SECRET}\n1: x\n", "exit 0", id="key-that-is-not-a-name"),
    ],
)
def test_a_failure_prints_nothing(uv: Uv, capfd, output: str, ending: str) -> None:
    uv.prints(output, ending)

    assert masked_inventory.main("fixture_host") == 1
    assert capfd.readouterr() == ("", "")


@pytest.mark.parametrize(("ending", "status"), [("exit 23", 1), ("kill -INT 0", 130)])
def test_the_command_discloses_nothing_when_it_fails_or_is_interrupted(
    uv: Uv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str, status: int
) -> None:
    uv.prints(f"derived: {SECRET}\n", ending)
    monkeypatch.setenv("PYTHON", sys.executable)
    monkeypatch.setenv("HOME", str(tmp_path))

    # Ctrl-C reaches the whole process group, which must not be pytest's own.
    result = subprocess.run(
        [REPO_ROOT / "inspect.sh", "vars", "fixture_host"],
        capture_output=True, text=True, start_new_session=True,
    )

    assert (result.returncode, result.stdout, result.stderr) == (status, "", "")
    assert uv.asked()[0] == INVENTORY_COMMAND


def test_output_that_cannot_be_written_fails_quietly(
    uv: Uv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uv.prints("ordinary: visible\n")
    monkeypatch.setenv("PYTHON", sys.executable)
    monkeypatch.setenv("HOME", str(tmp_path))

    with open("/dev/full", "w") as full:
        result = subprocess.run(
            [REPO_ROOT / "inspect.sh", "vars", "fixture_host"],
            stdout=full, stderr=subprocess.PIPE, text=True,
        )

    assert (result.returncode, result.stderr) == (1, "")


@pytest.mark.parametrize(
    ("argument", "asked", "vault"),
    [
        ("fixture_host", "run --locked python -m scripts.masked_inventory fixture_host",
         "{state}/vault-pass ids"),
        ("--graph", "run --locked ansible-inventory -i inventory/hosts.yml --graph", "none none"),
    ],
)
@pytest.mark.parametrize(("ending", "status"), [("exit 0", 0), ("exit 24", 1)])
def test_vars_reads_the_vault_only_for_a_host_and_takes_no_lock(
    uv: Uv, tmp_path: Path, monkeypatch, capfd, argument, asked, vault, ending, status
) -> None:
    uv.prints(GRAPH, ending)
    (tmp_path / "vault-pass").touch()
    monkeypatch.setattr(live_execution, "FLEET_STATE", tmp_path)
    monkeypatch.setattr(live_execution, "LOCK_FILE", tmp_path / "lock")
    monkeypatch.delenv("ANSIBLE_VAULT_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("ANSIBLE_VAULT_IDENTITY_LIST", "ids")

    assert live_command.main("inspect.sh", ["vars", argument]) == status
    output, errors = capfd.readouterr()
    assert output == GRAPH
    if argument == "--graph":
        assert errors == ""
    assert uv.asked() == [asked, vault.format(state=tmp_path)]
    assert not (tmp_path / "lock").exists()
