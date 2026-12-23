"""What ./vault.sh guarantees at moments a black-box run cannot reach."""

from __future__ import annotations

import fcntl
import os
import signal
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import vault_operations  # noqa: E402

PLANTED = "planted-secret-marker"
UNSET = ["unset", "doomed"]


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A throwaway encrypted vault, alone in its directory."""
    pass_file = tmp_path / "vault-pass"
    pass_file.write_text("throwaway\n", encoding="utf-8")
    path = tmp_path / "inventory/vault.yml"
    path.parent.mkdir()
    monkeypatch.setattr(vault_operations, "PASS_FILE", pass_file)
    monkeypatch.setattr(vault_operations, "VAULT", path)
    monkeypatch.setattr(vault_operations, "interrupts", vault_operations.Interrupts())
    encrypt_into(path, "---\nkept: 1\ndoomed: 2\n")
    handled = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
    handlers = [signal.getsignal(number) for number in handled]
    yield path
    for number, handler in zip(handled, handlers, strict=True):
        signal.signal(number, handler)


def encrypt_into(path: Path, text: str) -> None:
    path.write_bytes(vault_operations.encrypt(text, vault_operations.live_secret()))


def assert_untouched(vault: Path, original: bytes) -> None:
    assert vault.read_bytes() == original
    assert list(vault.parent.iterdir()) == [vault]


def test_a_signal_before_the_commit_point_changes_nothing(
    vault: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    original = vault.read_bytes()
    # The fsync happens while the staged file exists.
    monkeypatch.setattr(os, "fsync", lambda _: os.kill(os.getpid(), signal.SIGTERM))

    assert vault_operations.main(UNSET) == 1

    assert capfd.readouterr() == ("", "unset doomed: FAIL (interrupted)\n")
    assert_untouched(vault, original)


def test_a_signal_after_the_commit_point_still_reports_success(
    vault: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    replace = Path.replace

    def interrupted_replace(path: Path, target: Path) -> None:
        os.kill(os.getpid(), signal.SIGHUP)
        replace(path, target)
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(Path, "replace", interrupted_replace)

    assert vault_operations.main(UNSET) == 0

    assert capfd.readouterr() == ("unset doomed: PASS\n", "")
    text = vault_operations.decrypt(vault.read_bytes(), vault_operations.live_secret())
    assert text == "---\nkept: 1\n"


def test_a_failed_replace_leaves_the_original_and_no_temporary_file(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = vault.read_bytes()

    def failed_replace(path: Path, target: Path) -> None:
        raise PermissionError(13, "Permission denied", str(target))

    monkeypatch.setattr(Path, "replace", failed_replace)

    assert vault_operations.main(UNSET) == 1

    assert_untouched(vault, original)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        pytest.param(f"kept: {PLANTED}: {PLANTED}\n", "ScannerError at line 1", id="syntax"),
        pytest.param(
            f"kept: {PLANTED}\nkept: {PLANTED}\n", "DuplicateKeyError at line 2", id="duplicate-key"
        ),
    ],
)
def test_a_yaml_error_names_the_line_and_never_the_value(
    vault: Path, tmp_path: Path, capfd: pytest.CaptureFixture[str], text: str, reason: str
) -> None:
    encrypt_into(vault, text)
    source = tmp_path / "source"
    source.write_text(PLANTED, encoding="utf-8")
    source.chmod(0o600)

    assert vault_operations.main(["set", "added", "--from-file", str(source), "--create"]) == 1

    assert capfd.readouterr() == ("", f"set added: FAIL (invalid YAML: {reason})\n")


def test_an_unexpected_error_names_its_kind_and_never_its_message(
    vault: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def broken(*_: object) -> None:
        raise RuntimeError(PLANTED)

    monkeypatch.setattr(vault_operations, "encrypt", broken)

    assert vault_operations.main(UNSET) == 1

    output, error = capfd.readouterr()
    assert output == ""
    assert error.startswith("unset doomed: FAIL (RuntimeError at vault_operations.py:")
    assert PLANTED not in error


def test_a_second_change_is_refused_while_the_first_holds_the_vault(
    vault: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    original = vault.read_bytes()
    holder = os.open(vault.parent, os.O_RDONLY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        assert vault_operations.main(UNSET) == 1
    finally:
        os.close(holder)

    assert "another vault command is changing this vault" in capfd.readouterr().err
    assert_untouched(vault, original)
    assert vault_operations.main(UNSET) == 0


def test_a_file_owned_by_someone_else_is_refused(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "source"
    source.write_text(PLANTED, encoding="utf-8")
    source.chmod(0o600)
    original = vault.read_bytes()
    monkeypatch.setattr(os, "getuid", lambda: source.stat().st_uid + 1)

    assert vault_operations.main(["set", "added", "--from-file", str(source), "--create"]) == 1
    assert "only you can access" in capfd.readouterr().err
    assert_untouched(vault, original)

    with pytest.raises(SystemExit):
        vault_operations.main(["check"])
    assert "passphrase ownership: FAIL" in capfd.readouterr().out
