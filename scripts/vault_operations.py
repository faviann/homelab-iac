"""The operations of ./vault.sh. Plaintext and passphrases stay in this process's memory,
except in the tmpfs file that `edit` gives the editor."""

from __future__ import annotations

import argparse
import base64
import fcntl
import getpass
import io
import json
import os
import re
import secrets
import shutil
import signal
import stat
import string
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path

import yaml
from ansible.errors import AnsibleError
from ansible.parsing.dataloader import DataLoader
from ansible.parsing.vault import VaultLib, VaultSecret, get_file_vault_secret, is_encrypted
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError as RuamelError
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

import vault_command

VAULT_IN_GIT = "inventory/vault.yml"
VAULT = vault_command.ROOT / VAULT_IN_GIT
PASS_FILE = Path.home() / ".ansible/vault-pass"
CREDENTIALS = {
    "vault_proxmox_api_user": "Proxmox API user: ",
    "vault_proxmox_api_token_id": "Proxmox API token ID: ",
    "vault_proxmox_api_token_secret": "Proxmox API token secret: ",
}
# The chezmoi template that writes PASS_FILE reads the notes of this item.
BITWARDEN_ITEM = "dotfiles/ansible-vault-pass"
PASSPHRASE_ALPHABET = string.ascii_letters + string.digits + "!@#%*_-"
MISSING = object()


class Failure(Exception):
    """An expected failure. The message is printed, so it never holds a vault value."""


# --- Terminal and signals


def say(line: str, stream: int = 1) -> None:
    # Unbuffered, because after a hangup the terminal is gone and the work must still finish.
    with suppress(OSError):
        os.write(stream, f"{line}\n".encode())


HANDLED_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)


class Interrupts:
    """HUP, INT, QUIT and TERM end a prompt at once. Elsewhere they wait for the next check(), so
    they never cut a cleanup short. The last check() is the commit point: after it, a signal
    changes nothing."""

    received = False
    prompting = False

    def receive(self, *_: object) -> None:
        self.received = True
        if self.prompting:
            self.prompting = False
            self.check()

    def check(self) -> None:
        if self.received:
            raise Failure("interrupted")


interrupts = Interrupts()


def require_terminal() -> None:
    if not (os.isatty(0) and os.isatty(1)):
        raise Failure("needs a terminal")


def ask(question: str, hidden: bool = False) -> str:
    interrupts.prompting = True
    try:
        interrupts.check()
        if hidden:
            return getpass.getpass(question)
        # input() would write the question to stderr, which may be redirected.
        os.write(1, question.encode())
        return input()
    except EOFError:
        return ""
    finally:
        interrupts.prompting = False


# --- Files and encryption


@contextmanager
def changing_vault() -> Iterator[None]:
    """Held from before the vault is read until it is published, so no edit is lost."""
    for number in HANDLED_SIGNALS:
        signal.signal(number, interrupts.receive)
    directory = os.open(VAULT.parent, os.O_RDONLY)
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failure("another vault command is changing this vault") from None
        yield
    finally:
        # The outcome is settled. Python restores the default actions while it exits, and a late
        # signal, such as the copy uv passes on, would then replace the exit status.
        for number in HANDLED_SIGNALS:
            signal.signal(number, signal.SIG_IGN)
        os.close(directory)


@contextmanager
def staged(target: Path, data: bytes) -> Iterator[Path]:
    """A complete mode-600 file beside target, removed unless the block moves it into place."""
    descriptor, name = tempfile.mkstemp(prefix=f"{target.name}.tmp.", dir=target.parent)
    path = Path(name)
    try:
        with open(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(descriptor)
        yield path
    finally:
        path.unlink(missing_ok=True)


def write_private(target: Path, data: bytes) -> None:
    with staged(target, data) as path:
        path.replace(target)


def live_secret() -> VaultSecret:
    try:
        secret = get_file_vault_secret(filename=str(PASS_FILE), loader=DataLoader())
        secret.load()
    except AnsibleError:
        raise Failure(f"passphrase file missing, unreadable or empty: {PASS_FILE}") from None
    return secret


def encrypt(text: str, secret: VaultSecret) -> bytes:
    return VaultLib([("default", secret)]).encrypt(text)


def decrypt(data: bytes, secret: VaultSecret, name: str = VAULT_IN_GIT) -> str:
    try:
        return VaultLib([("default", secret)]).decrypt(data).decode()
    except (AnsibleError, UnicodeDecodeError):
        raise Failure(f"cannot decrypt {name}") from None


def current_text(secret: VaultSecret, may_ask: bool = False) -> str:
    if not VAULT.exists():
        return "---\n"
    data = VAULT.read_bytes()
    if is_encrypted(data):
        return decrypt(data, secret)
    question = "Vault is unencrypted. Encrypt and replace it? [y/N] "
    if may_ask and ask(question) in ("y", "Y", "yes", "YES"):
        return data.decode()
    raise Failure("the vault is not encrypted")


def version_in_git(revision: str, secret: VaultSecret) -> str:
    name = f"{revision}:{VAULT_IN_GIT}"
    shown = subprocess.run(["git", "show", name], cwd=vault_command.ROOT, stdout=subprocess.PIPE)
    if shown.returncode != 0:
        raise Failure(f"git cannot show {name}")
    return decrypt(shown.stdout, secret, name)


# --- YAML. PyYAML reads values as Ansible does. ruamel only keeps the presentation.

# An edit is the new text and the mapping Ansible must read from it.
Edit = tuple[str, dict]


def parse_yaml(load: Callable[[str], object], text: str) -> object:
    try:
        return load(text)
    except (yaml.YAMLError, RuamelError, ValueError) as error:
        # The message quotes the text, so only the kind and the line may leave.
        mark = getattr(error, "problem_mark", None)
        line = f" at line {mark.line + 1}" if mark else ""
        raise Failure(f"invalid YAML: {type(error).__name__}{line}") from None


def read_mapping(text: str) -> dict:
    value = parse_yaml(yaml.safe_load, text)
    if not isinstance(value, dict):
        raise Failure("the vault is not a YAML mapping")
    return value


def round_trip() -> YAML:
    ruamel = YAML(typ="rt")
    ruamel.preserve_quotes = True
    ruamel.width = sys.maxsize
    return ruamel


def dump(document: object, original: str) -> str:
    ruamel = round_trip()
    ruamel.explicit_start = original.startswith("---")
    stream = io.StringIO()
    ruamel.dump(document, stream)
    return stream.getvalue()


def with_values(text: str, values: dict[str, str]) -> Edit:
    # A new vault is only "---", which reads as None.
    expected = (parse_yaml(yaml.safe_load, text) or {}) | values
    document = parse_yaml(round_trip().load, text) or {}
    for key, value in values.items():
        # Quoted, because ruamel writes yes and 12:34 plain and Ansible reads True and 754.
        document[key] = DoubleQuotedScalarString(value)
    return dump(document, text), expected


def without_key(text: str, key: str) -> str:
    """Cut the key's own lines, so that every other line stays byte-identical."""
    lines = text.splitlines(keepends=True)
    starts = [(node.value, node.start_mark.line) for node, _ in yaml.compose(text).value]
    first = next(line for name, line in starts if name == key)
    end = min((line for _, line in starts if line > first), default=len(lines))
    # Comments and blank lines that end the span sit above the next key.
    while end > first + 1 and (lines[end - 1].startswith("#") or not lines[end - 1].strip()):
        end -= 1
    return "".join(lines[:first] + lines[end:])


def usable_credential(value: object) -> bool:
    text = value.strip() if isinstance(value, str) else ""
    return text not in ("", "REPLACE_ME", "<REPLACE_ME>") and not text.startswith("REPLACE_WITH_")


# --- Edits


def configure(_: argparse.Namespace, secret: VaultSecret) -> Edit:
    text = current_text(secret, may_ask=True)
    values = {key: ask(question, hidden=key.endswith("_secret")) for key, question in CREDENTIALS.items()}
    for key, value in values.items():
        if not usable_credential(value):
            raise Failure(f"{key} is empty or a placeholder")
    return with_values(text, values)


def edit(_: argparse.Namespace, secret: VaultSecret) -> Edit:
    text = current_text(secret, may_ask=True)
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    with tempfile.TemporaryDirectory(prefix="homelab-vault.", dir="/dev/shm") as workspace:
        path = Path(workspace, "vault.yml")
        write_private(path, text.encode())
        if subprocess.run([*editor.split(), path]).returncode != 0:
            raise Failure("the editor failed")
        text = path.read_bytes().decode()
    return text, read_mapping(text)


def read_source(path: str) -> str:
    # Judged and read through one descriptor, so the file cannot be swapped in between.
    # O_NONBLOCK keeps the open from waiting on a FIFO.
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(descriptor, "rb") as source:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Failure("the source must be a regular file that only you can access")
        if VAULT.exists() and os.path.samestat(info, VAULT.stat()):
            raise Failure("the source is the vault itself")
        try:
            return source.read().decode()
        except UnicodeDecodeError:
            raise Failure("the source is not UTF-8") from None


def set_key(args: argparse.Namespace, secret: VaultSecret) -> Edit:
    value = read_source(args.from_file)
    if args.strip_final_newline:
        value = value.removesuffix("\n")
    text = current_text(secret)
    exists = args.key in (parse_yaml(yaml.safe_load, text) or {})
    if exists != (args.mode == "replace"):
        raise Failure("the key already exists" if exists else "no such key")
    return with_values(text, {args.key: value})


def unset_key(args: argparse.Namespace, secret: VaultSecret) -> Edit:
    text = current_text(secret)
    expected = read_mapping(text)
    if args.key not in expected:
        raise Failure("no such key")
    del expected[args.key]
    return without_key(text, args.key), expected


def merge(_: argparse.Namespace, secret: VaultSecret) -> Edit:
    # Index stages 1, 2 and 3 are the base, ours and theirs of this conflict, which stays
    # correct for every commit a rebase replays.
    texts = [version_in_git(f":{stage}", secret) for stage in (1, 2, 3)]
    base, ours, theirs = (read_mapping(text) for text in texts)
    changes, conflicts = {}, []
    for key in sorted(base.keys() | ours.keys() | theirs.keys()):
        old, mine, other = (version.get(key, MISSING) for version in (base, ours, theirs))
        if mine == other or other == old:
            continue
        if mine == old:
            changes[key] = other
        else:
            conflicts.append(key)
    for key in conflicts:
        say(f"conflict: {key}")
    if conflicts:
        raise Failure("both sides changed the same keys")

    document, incoming = (parse_yaml(round_trip().load, text) for text in texts[1:])
    for key, value in changes.items():
        if value is MISSING:
            say(f"removed: {key}")
            del document[key], ours[key]
        else:
            say(f"{'changed' if key in ours else 'added'}: {key}")
            document[key], ours[key] = incoming[key], value
    if not changes:
        say("no key changes")
    return dump(document, texts[1]), ours


EDITS: dict[str, Callable[[argparse.Namespace, VaultSecret], Edit]] = {
    "configure": configure,
    "edit": edit,
    "set": set_key,
    "unset": unset_key,
    "merge": merge,
}


def change_vault(label: str, args: argparse.Namespace) -> None:
    if args.operation in ("configure", "edit"):
        require_terminal()
    with changing_vault():
        secret = live_secret()
        text, expected = EDITS[args.operation](args, secret)
        if read_mapping(text) != expected:
            raise Failure("Ansible would not read the new text as intended")
        with staged(VAULT, encrypt(text, secret)) as path:
            interrupts.check()
            path.replace(VAULT)
    say(f"{label}: PASS")


# --- Read-only operations


def check() -> None:
    vault = VAULT.read_bytes() if VAULT.exists() else b""
    info = PASS_FILE.stat() if PASS_FILE.exists() else None
    text = content = None
    with suppress(Failure):
        text = decrypt(vault, live_secret())
        content = read_mapping(text)
    results = {
        "vault header": re.match(rb"\$ANSIBLE_VAULT;1\.[12];AES256[;\n]", vault),
        "passphrase file": info and stat.S_ISREG(info.st_mode),
        "passphrase nonempty": info and info.st_size,
        "passphrase ownership": info and info.st_uid == os.getuid(),
        "passphrase permissions": info and not info.st_mode & 0o077,
        "decryptability": text is not None,
        "YAML mapping": content is not None,
        **{key: usable_credential((content or {}).get(key)) for key in CREDENTIALS},
    }
    for name, passed in results.items():
        say(f"{name}: {'PASS' if passed else 'FAIL'}")
    if not all(results.values()):
        sys.exit(1)


def diff(ref: str) -> None:
    secret = live_secret()
    base = read_mapping(version_in_git(ref, secret))
    current = read_mapping(decrypt(VAULT.read_bytes(), secret))
    changed = [key for key in sorted(base.keys() | current.keys())
               if base.get(key, MISSING) != current.get(key, MISSING)]
    for key in changed:
        kind = "added" if key not in base else "removed" if key not in current else "changed"
        say(f"{kind}: {key}")
    if not changed:
        say("no key changes")


# --- Rotation


def bw(*arguments: str, stdin: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["bw", *arguments], input=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def bitwarden_item() -> dict | None:
    shown = bw("get", "item", BITWARDEN_ITEM)
    return json.loads(shown.stdout) if shown.returncode == 0 else None


def unlock_bitwarden() -> None:
    status = json.loads(bw("status").stdout or "{}").get("status")
    if status == "locked":
        # bw asks for the master password itself and prints only a session token.
        unlock = subprocess.run(["bw", "unlock", "--raw"], stdout=subprocess.PIPE)
        if unlock.returncode != 0:
            raise Failure("bitwarden unlock failed")
        os.environ["BW_SESSION"] = unlock.stdout.decode().strip()
    elif status != "unlocked":
        raise Failure(f"bitwarden is not unlocked (status: {status})")
    # If the session expires, bw must fail instead of waiting at a hidden prompt.
    os.environ["BW_NOINTERACTION"] = "true"


def publish_to_bitwarden(item: dict, passphrase: str) -> bool | None:
    """Whether Bitwarden now holds the passphrase, or None when that cannot be told."""
    payload = base64.b64encode(json.dumps(item | {"notes": passphrase}).encode())
    if bw("edit", "item", item["id"], stdin=payload).returncode == 0:
        return True
    # The server may have saved a failed or killed edit. Without a sync, bw answers from its cache.
    held = bitwarden_item() if bw("sync").returncode == 0 else None
    return None if held is None else held["notes"] == passphrase


def rekey(text: str) -> tuple[str, bytes]:
    passphrase = "".join(secrets.choice(PASSPHRASE_ALPHABET) for _ in range(32))
    say("new passphrase: PASS")
    secret = VaultSecret(passphrase.encode())
    ciphertext = encrypt(text, secret)
    say("rekey: PASS")
    if decrypt(ciphertext, secret) != text:
        raise Failure("the new passphrase does not decrypt the vault")
    say("new passphrase decrypts the vault: PASS")
    return passphrase, ciphertext


def refresh_live_passphrase(passphrase: str, ciphertext: bytes) -> None:
    try:
        # Only this target: a bare apply would also run every unrelated run_ script.
        applied = subprocess.run(["chezmoi", "apply", PASS_FILE], capture_output=True)
        if applied.returncode != 0:
            raise Failure("chezmoi apply failed")
        say("chezmoi apply: PASS")
        decrypt(ciphertext, live_secret())
        say("live passphrase decrypts the vault: PASS")
    except (Failure, OSError):
        try:
            write_private(PASS_FILE, f"{passphrase}\n".encode())
            say("rotate: recovered (live passphrase file rolled forward)", stream=2)
        except OSError:
            say(f"rotate: CRITICAL (run chezmoi apply {PASS_FILE}, then verify)", stream=2)
        raise


def rotate() -> None:
    require_terminal()
    for command in ("bw", "chezmoi"):
        if shutil.which(command) is None:
            raise Failure(f"required command not found: {command}")
    with changing_vault():
        old_ciphertext = VAULT.read_bytes()
        text = decrypt(old_ciphertext, live_secret())
        unlock_bitwarden()
        if ask("Rotate the vault passphrase? Type 'yes' to continue: ") != "yes":
            say("rotate: ABORTED (nothing changed)")
            return
        passphrase, ciphertext = rekey(text)
        item = bitwarden_item()
        if item is None:
            raise Failure("cannot read the bitwarden item, nothing changed")
        # Outside the working tree, so that neither file can be swept into a commit.
        stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
        backup = PASS_FILE.with_name(f"vault.yml.bak.{stamp}")
        write_private(backup, old_ciphertext)
        say("ciphertext backup: PASS")

        with staged(VAULT, ciphertext) as path:
            interrupts.check()
            # Bitwarden first: until it holds the new passphrase, nothing local has changed.
            try:
                published = publish_to_bitwarden(item, passphrase)
                if published:
                    say("bitwarden publish: PASS")
                    path.replace(VAULT)
            except (OSError, ValueError):
                published = None
            if published is None:
                say("rotate: bitwarden may hold the new passphrase, but the vault and the live "
                    "passphrase file still use the old one. Do not run chezmoi apply. "
                    "Run ./vault.sh rotate again.", stream=2)
                unpublished = PASS_FILE.with_name(f"vault.yml.new.{stamp}")
                write_private(unpublished, ciphertext)
                raise Failure(f"the vault for the new passphrase is saved as {unpublished}")
            if not published:
                raise Failure("could not publish the new passphrase to bitwarden, nothing changed")
        refresh_live_passphrase(passphrase, ciphertext)
    say("rotate: PASS")
    say(f"Backup of the old ciphertext retained at {backup}")
    # docs/bootstrap-node.md gives the same line.
    say("Refresh the bootstrap node: once the rekeyed vault is on main, "
        "run ./run.sh --limit bootstrap from main before the 03:00 nightly deploy")


def main(arguments: Sequence[str]) -> int:
    args = vault_command.parse(arguments)
    target = vars(args).get("key") or vars(args).get("ref")
    label = f"{args.operation} {target}" if target else args.operation
    try:
        if args.operation == "check":
            check()
        elif args.operation == "diff":
            diff(args.ref)
        elif args.operation != "rotate":
            change_vault(label, args)
        elif args.dry_run:
            rekey(decrypt(VAULT.read_bytes(), live_secret()))
            say("rotate --dry-run: PASS")
        else:
            rotate()
        return 0
    except Failure as failure:
        reason = str(failure)
    except OSError as error:
        reason = f"{error.strerror}: {error.filename}"
    except Exception as error:
        # Its message could quote a vault value.
        here = [frame for frame in traceback.extract_tb(error.__traceback__) if frame.filename == __file__]
        reason = f"{type(error).__name__} at {Path(__file__).name}:{here[-1].lineno}"
    say(f"{label}: FAIL ({reason})", stream=2)
    return 1


if __name__ == "__main__":
    # Until a change starts there is nothing to clean up, so Ctrl-C just ends the process.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    sys.exit(main(sys.argv[1:]))
