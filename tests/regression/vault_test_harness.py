"""Runs the real ``vault.sh`` against a throwaway repository, home, and passphrase."""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pexpect
import yaml
from ansible.errors import AnsibleError
from ansible.parsing.vault import VaultLib, VaultSecret

REPO_ROOT = Path(__file__).resolve().parents[2]
FAKES = Path(__file__).parent / "fixtures/vault"
HEADER = b"$ANSIBLE_VAULT;1.1;AES256\n"
BITWARDEN_ITEM = {
    "id": "11111111-2222-3333-4444-555555555555",
    "name": "dotfiles/ansible-vault-pass",
    "login": {"password": None},
    "fields": [],
}
# Only a hang reaches this; a loaded machine must not.
TIMEOUT = 300


def run_vault_tty(
    repo: Path,
    env: dict[str, str],
    interactions: list[tuple[str, str]],
    *args: str,
) -> tuple[int, str]:
    """Run ``vault.sh`` on a pseudo-terminal and answer its prompts."""
    child = pexpect.spawn(
        str(repo / "vault.sh"),
        list(args),
        cwd=repo,
        env=env,
        encoding="utf-8",
        codec_errors="replace",
        timeout=TIMEOUT,
    )
    transcript: list[str] = []
    for prompt, response in interactions:
        if child.expect_exact([prompt, pexpect.EOF]) == 1:
            transcript.append(child.before)
            break
        transcript.extend((child.before, prompt))
        if "secret" in prompt.lower():
            assert child.waitnoecho(), "a secret prompt left the terminal echo on"
        child.send(response)
    if not child.eof():
        child.expect(pexpect.EOF)
        transcript.append(child.before)
    child.close()
    returncode = child.exitstatus
    if returncode is None:
        returncode = 128 + (child.signalstatus or 0)
    return returncode, "".join(transcript)


def _vault_lib(passphrase: str) -> VaultLib:
    return VaultLib([("default", VaultSecret(passphrase.strip().encode()))])


def encrypt(plaintext: str, passphrase: str) -> bytes:
    return _vault_lib(passphrase).encrypt(plaintext)


def decrypt(ciphertext: bytes, passphrase: str) -> str | None:
    """The plaintext, or None when this passphrase does not open the ciphertext."""
    try:
        return _vault_lib(passphrase).decrypt(ciphertext).decode("utf-8")
    except AnsibleError:
        return None


class VaultRepo:
    """A repository holding the real command and an encrypted vault.

    ``secret`` is part of the passphrase and of every value worth protecting.
    Every run is checked for disclosing it or leaving it, or any other new file,
    behind, so no test has to repeat that.
    """

    def __init__(self, directory: Path) -> None:
        self.root = directory / "repo"
        self.home = directory / "home"
        self.state = directory / "state"
        self.secret = uuid.uuid4().hex
        self.vault = self.root / "inventory/vault.yml"
        self.passphrase_file = self.home / ".ansible/vault-pass"
        for path in (self.vault, self.passphrase_file, self.state / "events.jsonl"):
            path.parent.mkdir(parents=True)

        for name in (
            "vault.sh",
            "pyproject.toml",
            "uv.lock",
            "ansible.cfg",
            "scripts/vault_command.py",
            "scripts/vault_operations.py",
        ):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / name, self.root / name)
        (self.root / ".venv").symlink_to(REPO_ROOT / ".venv", target_is_directory=True)

        # The system directories hold no real bw or chezmoi. The caller's PATH does, and
        # it would take over from a fake that cannot start.
        bin_dir = directory / "bin"
        shutil.copytree(FAKES, bin_dir)
        (bin_dir / "uv").symlink_to(shutil.which("uv"))
        self.chezmoi = bin_dir / "chezmoi"
        self.env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(self.home),
            "EDITOR": str(bin_dir / "editor"),
            "VAULT_TEST_REPO": str(self.root),
            "VAULT_TEST_STATE": str(self.state),
        }

        self.old_passphrase = f"old-passphrase-{self.secret}"
        self.set_live_passphrase(self.old_passphrase)
        self.bitwarden_file = self.state / "bitwarden-item.json"
        self.bitwarden_file.write_text(
            json.dumps({**BITWARDEN_ITEM, "notes": self.old_passphrase}), encoding="utf-8"
        )

    def set_live_passphrase(self, passphrase: str) -> None:
        self.passphrase_file.write_text(f"{passphrase}\n", encoding="utf-8")
        self.passphrase_file.chmod(0o600)

    def write(self, plaintext: str) -> bytes:
        """Replace the vault with this content, encrypted, and return its bytes."""
        self.vault.write_bytes(encrypt(plaintext, self.old_passphrase))
        return self.vault.read_bytes()

    def read(self) -> str:
        """The vault's content, opened the way Ansible does: with the live file."""
        plaintext = decrypt(
            self.vault.read_bytes(), self.passphrase_file.read_text(encoding="utf-8")
        )
        assert plaintext is not None, "the live passphrase does not open the vault"
        return plaintext

    def mapping(self) -> dict[str, object]:
        return yaml.safe_load(self.read())

    def bitwarden(self) -> dict[str, object]:
        return json.loads(self.bitwarden_file.read_text(encoding="utf-8"))

    def events(self) -> list[dict[str, object]]:
        log = self.state / "events.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def run(
        self, *args: str, cwd: Path | None = None, input: str = ""
    ) -> subprocess.CompletedProcess[str]:
        with self._checked() as output:
            result = subprocess.run(
                [str(self.root / "vault.sh"), *args],
                cwd=cwd or self.root,
                env=self.env,
                input=input,
                capture_output=True,
                text=True,
                timeout=TIMEOUT,
            )
            output.append(result.stdout + result.stderr)
        return result

    def run_tty(self, interactions: list[tuple[str, str]], *args: str) -> tuple[int, str]:
        with self._checked() as output:
            returncode, transcript = run_vault_tty(
                self.root, self.env, interactions, *args
            )
            output.append(transcript)
        return returncode, transcript

    def git(self, *args: str, input: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=self.root,
            env={**self.env, "GIT_EDITOR": "true"},
            input=input,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )

    @contextmanager
    def _checked(self) -> Iterator[list[str]]:
        files = self._files()
        vault = self.vault.read_bytes() if self.vault.exists() else None
        output: list[str] = []
        yield output
        assert self.secret not in "".join(output)
        if vault != (self.vault.read_bytes() if self.vault.exists() else None):
            assert self.vault.read_bytes().startswith(HEADER)
        # rotate keeps ciphertext copies in ~/.ansible on purpose.
        kept = set(self.passphrase_file.parent.glob("vault.yml.*"))
        assert self._files() - files - kept <= {self.vault}
        for path in self._files() - {self.vault, self.passphrase_file}:
            assert self.secret.encode() not in path.read_bytes(), path
        for event in self.events():
            assert not Path(event.get("workspace", "/nonexistent")).exists()

    def _files(self) -> set[Path]:
        """Files in the repository and home, without git's, Python's, and uv's own."""
        own = {".git", ".cache", "__pycache__"}
        return {
            path
            for root in (self.root, self.home)
            for path in root.rglob("*")
            if path.is_file() and not own.intersection(path.parts)
        }
