#!/usr/bin/env python3
"""The contract of ``./vault.sh``, seen from outside.

Each test runs the real command with real encryption in a throwaway repository.
Only programs from outside the repository are faked: Bitwarden, chezmoi, and the
editor. ``VaultRepo`` checks after every run that no secret was disclosed or left
behind, so the tests do not repeat it.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from vault_test_harness import BITWARDEN_ITEM, HEADER, REPO_ROOT, VaultRepo, decrypt, encrypt


BOOTSTRAP_NODE_DOC = REPO_ROOT / "docs/bootstrap-node.md"
CREDENTIAL_KEYS = [
    "vault_proxmox_api_user",
    "vault_proxmox_api_token_id",
    "vault_proxmox_api_token_secret",
]
Arrange = Callable[[VaultRepo], object]


def bash_bug(reason: str) -> pytest.MarkDecorator:
    """A bug of the Bash implementation. Remove the mark with the bug."""
    return pytest.mark.xfail(reason=reason, raises=AssertionError, strict=True)


def credentials(*values: object) -> str:
    """The three required keys as YAML lines, without those given as None."""
    return "".join(
        f"{key}: {json.dumps(value)}\n"
        for key, value in zip(CREDENTIAL_KEYS, values, strict=True)
        if value is not None
    )


# Presentation a mutation must not disturb: comments, quoting, a blank line, a
# block scalar, and a line longer than YAML writers like to keep.
HEAD = "---\n# operator note: rotate quarterly\n"


def tail(repo: VaultRepo) -> str:
    return f"""\
unrelated_scalar: keep-{repo.secret}  # inline comment
single_quoted: 'keep-me'
double_quoted: "keep-me"
unrelated_mapping:
  nested: true

# note about the block
unrelated_block: |
  block-line
vault_long_value: long-{"x" * 96}
"""


def plaintext(repo: VaultRepo) -> str:
    secret = repo.secret
    return HEAD + credentials(f"user-{secret}", f"id-{secret}", secret) + tail(repo)


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[VaultRepo]:
    repo = VaultRepo(tmp_path)
    repo.write(plaintext(repo))
    yield repo
    repo.vault.parent.chmod(0o755)


def source_file(repo: VaultRepo, path: Path, content: bytes | None = None) -> Path:
    if content is None:
        content = f"  {repo.secret}\tx  \n\n{repo.secret}\r\nline \n  end  \n".encode()
    path.write_bytes(content)
    path.chmod(0o600)
    return path


def assert_fail_line(output: str, label: str) -> None:
    pattern = rf"{re.escape(label)}: FAIL( \(.+\))?"
    assert any(re.fullmatch(pattern, line) for line in output.splitlines()), output


def use_wrong_passphrase(repo: VaultRepo) -> None:
    repo.set_live_passphrase(f"wrong-{repo.secret}")


def make_unpublishable(repo: VaultRepo) -> None:
    repo.vault.parent.chmod(0o555)


# --- grammar -----------------------------------------------------------------


def test_help_advertises_every_operation(repo: VaultRepo) -> None:
    result = repo.run("--help")

    assert result.returncode == 0
    assert {
        "configure", "edit", "check", "diff", "set", "unset", "merge", "rotate"
    } <= set(result.stdout.split())


SET = ("set", "vault_new", "--from-file", "source")
REDIRECTIONS = (
    "--bw-item", "--bw-field", "--vault-file", "--live-pass-file",
    "BW_ITEM", "BW_FIELD", "VAULT_FILE", "LIVE_PASS_FILE",
)


@pytest.mark.parametrize(
    "arguments",
    [
        (),
        ("unknown",),
        ("configure", "value"),
        ("edit", "value"),
        ("check", "value"),
        ("merge", "HEAD"),
        ("diff", "--stat"),
        ("diff", "HEAD", "HEAD"),
        # A transfer names its intent once, and only a file can carry the value.
        SET,
        (*SET, "--create", "--replace"),
        (*SET, "--replace", "--create"),
        (*SET, "--create", "--create"),
        ("set", "vault_new", "--create"),
        ("set", "vault_new", "--from-value", "value", "--create"),
        ("set", "vault_new", "--from-env", "HOME", "--create"),
        ("set", "vault_new", "value", "--create"),
        ("unset",),
        ("unset", "unrelated_scalar", "single_quoted"),
        ("unset", "--from-file"),
        ("rotate", "--dry-run", "--dry-run"),
        # Nothing may point a rotation at another item or file.
        *(("rotate", name, "value") for name in REDIRECTIONS),
        *(("rotate", f"{name}=value") for name in REDIRECTIONS),
    ],
    ids=lambda arguments: " ".join(arguments) or "nothing",
)
def test_invalid_grammar_exits_2_and_changes_nothing(
    repo: VaultRepo, arguments: tuple[str, ...]
) -> None:
    source_file(repo, repo.root / "source", b"value\n")
    before = repo.vault.read_bytes()

    result = repo.run(*arguments, input=repo.secret)

    assert result.returncode == 2
    assert repo.vault.read_bytes() == before


@pytest.mark.parametrize("operation", ["configure", "edit", "rotate"])
def test_interactive_operations_need_a_terminal(repo: VaultRepo, operation: str) -> None:
    before = repo.vault.read_bytes()

    result = repo.run(operation)

    assert result.returncode == 1
    assert_fail_line(result.stderr, operation)
    assert repo.vault.read_bytes() == before
    assert repo.events() == []


# --- check -------------------------------------------------------------------

CHECKS = [
    "vault header",
    "passphrase file",
    "passphrase nonempty",
    "passphrase ownership",
    "passphrase permissions",
    "decryptability",
    "YAML mapping",
    *CREDENTIAL_KEYS,
]
UNREADABLE = CHECKS[5:]
NOT_A_MAPPING = CHECKS[6:]


@pytest.mark.parametrize(
    ("arrange", "failing"),
    [
        pytest.param(lambda repo: None, [], id="valid"),
        pytest.param(
            lambda repo: repo.vault.write_text(plaintext(repo)),
            ["vault header", *UNREADABLE], id="unencrypted",
        ),
        pytest.param(
            lambda repo: repo.vault.write_text("$ANSIBLE_VAULT;garbage\n00\n"),
            ["vault header", *UNREADABLE], id="unknown-header",
        ),
        pytest.param(
            lambda repo: repo.vault.unlink(),
            ["vault header", *UNREADABLE], id="no-vault",
        ),
        pytest.param(
            lambda repo: repo.passphrase_file.unlink(), CHECKS[1:], id="no-passphrase"
        ),
        pytest.param(
            lambda repo: repo.passphrase_file.write_text(""),
            ["passphrase nonempty", *UNREADABLE], id="empty-passphrase",
        ),
        pytest.param(
            lambda repo: repo.passphrase_file.chmod(0o640),
            ["passphrase permissions"], id="group-readable-passphrase",
        ),
        pytest.param(
            lambda repo: repo.passphrase_file.chmod(0o604),
            ["passphrase permissions"], id="world-readable-passphrase",
        ),
        pytest.param(use_wrong_passphrase, UNREADABLE, id="wrong-passphrase"),
        pytest.param(
            lambda repo: repo.write(f"- {repo.secret}\n"), NOT_A_MAPPING, id="yaml-list"
        ),
        pytest.param(
            lambda repo: repo.write(f"k: [{repo.secret}\n"), NOT_A_MAPPING,
            id="malformed-yaml",
        ),
        *(
            pytest.param(
                lambda repo, values=values: repo.write(credentials(*values)),
                CREDENTIAL_KEYS, id=f"unusable-credentials-{index}",
            )
            for index, values in enumerate(
                [
                    (None, "", "REPLACE_ME"),
                    ("<REPLACE_ME>", "REPLACE_WITH_SYNTHETIC", "  REPLACE_ME\t"),
                    ("\t<REPLACE_ME>  ", "  REPLACE_WITH_SYNTHETIC  ", 5),
                ]
            )
        ),
    ],
)
def test_check_names_exactly_what_is_wrong(
    repo: VaultRepo, tmp_path: Path, arrange: Arrange, failing: list[str]
) -> None:
    arrange(repo)
    before = repo.vault.read_bytes() if repo.vault.exists() else None

    # From an unrelated directory: the command finds its own repository.
    result = repo.run("check", cwd=tmp_path)

    assert result.stdout.splitlines() == [
        f"{name}: {'FAIL' if name in failing else 'PASS'}" for name in CHECKS
    ]
    assert result.returncode == (1 if failing else 0)
    assert (repo.vault.read_bytes() if repo.vault.exists() else None) == before


# --- configure and edit --------------------------------------------------------


def credential_answers(*values: str) -> list[tuple[str, str]]:
    prompts = ("Proxmox API user: ", "Proxmox API token ID: ", "Proxmox API token secret: ")
    return [(prompt, f"{value}\n") for prompt, value in zip(prompts, values, strict=True)]


def typed_credentials(repo: VaultRepo) -> tuple[str, str, str]:
    # Ordinary surrounding whitespace belongs to the value.
    return "  new@pve  ", "\tnew-id  ", f"  new-{repo.secret}\t"


def test_configure_replaces_only_the_credentials(repo: VaultRepo) -> None:
    values = typed_credentials(repo)
    for name in ("USER", "TOKEN_ID", "TOKEN_SECRET"):
        repo.env[f"PROXMOX_API_{name}"] = "environment-must-not-win"

    returncode, output = repo.run_tty(credential_answers(*values), "configure")

    assert returncode == 0, output
    assert "configure: PASS" in output
    assert [repo.mapping()[key] for key in CREDENTIAL_KEYS] == list(values)
    assert repo.read().startswith(HEAD)
    assert repo.read().endswith(tail(repo))
    assert repo.run("check").returncode == 0


def test_configure_creates_a_missing_vault_with_only_the_credentials(
    repo: VaultRepo,
) -> None:
    repo.vault.unlink()
    values = typed_credentials(repo)

    returncode, output = repo.run_tty(credential_answers(*values), "configure")

    assert returncode == 0, output
    assert repo.mapping() == dict(zip(CREDENTIAL_KEYS, values, strict=True))
    assert repo.vault.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("position", "value"),
    [
        (0, "   "),
        (1, "REPLACE_ME"),
        (2, "<REPLACE_ME>"),
        (0, "REPLACE_WITH_SYNTHETIC"),
        (1, "  REPLACE_ME\t"),
        (2, "\t<REPLACE_ME>  "),
        (0, "  REPLACE_WITH_SYNTHETIC  "),
    ],
)
def test_configure_rejects_the_values_check_rejects(
    repo: VaultRepo, position: int, value: str
) -> None:
    before = repo.vault.read_bytes()
    values = list(typed_credentials(repo))
    values[position] = value

    returncode, _ = repo.run_tty(credential_answers(*values), "configure")

    assert returncode == 1
    assert repo.vault.read_bytes() == before


def test_edit_opens_the_complete_vault_privately_and_publishes_the_result(
    repo: VaultRepo, tmp_path: Path
) -> None:
    before = repo.vault.read_bytes()
    unrelated = Path("/dev/shm") / f"homelab-vault.unrelated-{repo.secret}"
    unrelated.mkdir()
    # VISUAL outranks EDITOR, and either may carry arguments.
    repo.env["VISUAL"] = f"{repo.env['EDITOR']} --wait"
    repo.env["EDITOR"] = "false"
    try:
        returncode, output = repo.run_tty([], "edit")

        assert unrelated.is_dir()
    finally:
        unrelated.rmdir()

    assert returncode == 0, output
    assert "edit: PASS" in output
    [editor] = repo.events()
    assert editor["argv"][1] == "--wait"
    assert editor["text"] == plaintext(repo)
    assert editor["modes"] == [0o700, 0o600]
    assert Path(editor["workspace"]).parent == Path("/dev/shm")
    # The repository holds the old ciphertext for as long as the editor is open.
    assert editor["tracked"].encode() == before
    assert repo.read() == plaintext(repo) + "editor_added: by-editor\n"


@pytest.mark.parametrize("operation", ["configure", "edit"])
@pytest.mark.parametrize("answer", ["n", "y"])
def test_an_unencrypted_vault_is_converted_only_on_confirmation(
    repo: VaultRepo, operation: str, answer: str
) -> None:
    original = plaintext(repo)
    repo.vault.write_text(original, encoding="utf-8")
    interactions = [("Encrypt and replace it? [y/N] ", f"{answer}\n")]
    if operation == "configure" and answer == "y":
        interactions += credential_answers(*typed_credentials(repo))

    returncode, output = repo.run_tty(interactions, operation)

    if answer == "n":
        assert returncode == 1, output
        assert repo.vault.read_text(encoding="utf-8") == original
        assert repo.events() == []
    else:
        assert returncode == 0, output
        assert repo.vault.read_bytes().startswith(HEADER)
        assert tail(repo) in repo.read()
        for editor in repo.events():
            assert editor["tracked"] == original


@pytest.mark.parametrize(
    ("operation", "arrange"),
    [
        pytest.param("configure", use_wrong_passphrase, id="configure-wrong-passphrase"),
        pytest.param("edit", use_wrong_passphrase, id="edit-wrong-passphrase"),
        pytest.param("configure", make_unpublishable, id="configure-unpublishable"),
        pytest.param("edit", make_unpublishable, id="edit-unpublishable"),
        pytest.param(
            "configure", lambda repo: repo.write(f"k: [{repo.secret}\n"),
            id="configure-malformed-vault",
        ),
        pytest.param(
            "edit", lambda repo: repo.env.update(VAULT_TEST_EDITOR_EXITS="97"),
            id="editor-fails",
        ),
        pytest.param(
            "edit",
            lambda repo: repo.env.update(VAULT_TEST_EDITOR_WRITES=f"- {repo.secret}\n"),
            id="editor-leaves-a-list",
        ),
        pytest.param(
            "edit",
            lambda repo: repo.env.update(VAULT_TEST_EDITOR_WRITES=f"k: [{repo.secret}\n"),
            id="editor-leaves-malformed-yaml",
        ),
    ],
)
def test_a_failed_interactive_change_keeps_the_original_bytes(
    repo: VaultRepo, operation: str, arrange: Arrange
) -> None:
    arrange(repo)
    before = repo.vault.read_bytes()
    interactions = (
        credential_answers(*typed_credentials(repo)) if operation == "configure" else []
    )

    returncode, output = repo.run_tty(interactions, operation)

    assert returncode == 1, output
    assert repo.vault.read_bytes() == before


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_an_interrupted_edit_keeps_the_original_bytes(
    repo: VaultRepo, number: signal.Signals
) -> None:
    before = repo.vault.read_bytes()
    repo.env["VAULT_TEST_EDITOR_SIGNALS"] = str(int(number))

    returncode, output = repo.run_tty([], "edit")

    assert returncode == 1, output
    assert len(repo.events()) == 1
    assert repo.vault.read_bytes() == before


def test_an_interrupted_configure_keeps_the_original_bytes(repo: VaultRepo) -> None:
    before = repo.vault.read_bytes()
    interactions = credential_answers(*typed_credentials(repo))
    interactions[-1] = (interactions[-1][0], "\x03")

    returncode, output = repo.run_tty(interactions, "configure")

    assert returncode == 1, output
    assert repo.vault.read_bytes() == before


@bash_bug("nothing locks the vault, so the later publish drops the earlier change")
def test_overlapping_changes_do_not_lose_one(repo: VaultRepo, tmp_path: Path) -> None:
    source = source_file(repo, tmp_path / "source")
    repo.env["VAULT_TEST_EDITOR_RUNS"] = json.dumps(
        [str(repo.root / "vault.sh"), "set", "vault_new", "--from-file", str(source), "--create"]
    )

    returncode, output = repo.run_tty([], "edit")

    assert returncode == 0, output
    [editor] = repo.events()
    status, meanwhile = editor["meanwhile"]
    assert repo.secret not in meanwhile
    assert repo.mapping()["editor_added"] == "by-editor"
    assert status == (0 if "vault_new" in repo.mapping() else 1), meanwhile


# --- set and unset -------------------------------------------------------------


def test_set_creates_a_key_and_touches_nothing_else(
    repo: VaultRepo, tmp_path: Path
) -> None:
    # A relative path belongs to the caller, not to the repository.
    caller = tmp_path / "caller"
    caller.mkdir()
    source = source_file(repo, caller / "source")
    source_file(repo, repo.root / "source", b"decoy\n")
    source_before = (source.read_bytes(), source.stat().st_mode, source.stat().st_mtime_ns)
    # A reader holding the old file keeps it whole: the vault is replaced, not rewritten.
    before = repo.vault.read_bytes()
    os.link(repo.vault, tmp_path / "old-vault")

    result = repo.run(*SET, "--create", cwd=caller)

    assert (result.returncode, result.stdout) == (0, "set vault_new: PASS\n"), result.stderr
    assert repo.mapping()["vault_new"].encode() == source.read_bytes()
    assert repo.read().startswith(plaintext(repo))
    assert repo.vault.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "old-vault").read_bytes() == before
    assert (source.read_bytes(), source.stat().st_mode, source.stat().st_mtime_ns) == source_before


def test_set_replaces_a_key_in_place_and_strips_one_newline_on_request(
    repo: VaultRepo, tmp_path: Path
) -> None:
    source = source_file(repo, tmp_path / "source", f"{repo.secret} \n\n".encode())
    key = CREDENTIAL_KEYS[2]

    result = repo.run(
        "set", key, "--from-file", str(source), "--replace", "--strip-final-newline"
    )

    assert (result.returncode, result.stdout) == (0, f"set {key}: PASS\n"), result.stderr
    assert repo.mapping()[key] == f"{repo.secret} \n"
    before, after = plaintext(repo).split(f'{key}: "{repo.secret}"\n')
    assert repo.read().startswith(before)
    assert repo.read().endswith(after)


@bash_bug("ruamel leaves text unquoted that YAML 1.1 reads as another type")
@pytest.mark.parametrize("value", ["yes", "on", "12:34"])
def test_set_stores_text_that_ansible_reads_back_as_the_same_text(
    repo: VaultRepo, tmp_path: Path, value: str
) -> None:
    source = source_file(repo, tmp_path / "source", value.encode())

    result = repo.run("set", "vault_new", "--from-file", str(source), "--create")

    assert result.returncode == 0, result.stderr
    assert repo.mapping()["vault_new"] == value


def symlink_to_source(repo: VaultRepo, path: Path) -> None:
    path.symlink_to(source_file(repo, path.with_name("target")))


@pytest.mark.parametrize(
    "make_source",
    [
        pytest.param(symlink_to_source, id="symlink"),
        pytest.param(lambda repo, path: path.mkdir(mode=0o700), id="directory"),
        pytest.param(lambda repo, path: os.mkfifo(path, 0o600), id="fifo"),
        pytest.param(lambda repo, path: source_file(repo, path).chmod(0o640), id="group"),
        pytest.param(lambda repo, path: source_file(repo, path).chmod(0o604), id="world"),
        pytest.param(lambda repo, path: None, id="missing"),
        pytest.param(
            lambda repo, path: source_file(repo, path, b"\xfe\xff \x00\x80\n"), id="not-utf8"
        ),
        pytest.param(lambda repo, path: os.link(repo.vault, path), id="the-vault-itself"),
    ],
)
def test_set_takes_only_a_private_regular_text_file(
    repo: VaultRepo, tmp_path: Path, make_source: Callable[[VaultRepo, Path], object]
) -> None:
    repo.vault.chmod(0o600)
    before = repo.vault.read_bytes()
    make_source(repo, tmp_path / "source")

    result = repo.run(*SET, "--create", cwd=tmp_path)

    assert (result.returncode, result.stdout) == (1, "")
    assert_fail_line(result.stderr, "set vault_new")
    assert repo.vault.read_bytes() == before


def test_set_does_not_read_a_dash_as_standard_input(repo: VaultRepo) -> None:
    before = repo.vault.read_bytes()

    result = repo.run(
        "set", "vault_new", "--from-file", "-", "--create", input=repo.secret
    )

    assert result.returncode == 1
    assert repo.vault.read_bytes() == before


CHANGE_BY_LABEL = {
    "set unrelated_scalar": ("--create",),
    "set vault_absent": ("--replace",),
    "unset vault_absent": (),
}


@pytest.mark.parametrize("label", CHANGE_BY_LABEL)
def test_a_key_is_never_silently_overwritten_created_or_missed(
    repo: VaultRepo, tmp_path: Path, label: str
) -> None:
    source = source_file(repo, tmp_path / "source")
    before = repo.vault.read_bytes()
    transfer = ("--from-file", str(source)) if label.startswith("set") else ()

    result = repo.run(*label.split(), *transfer, *CHANGE_BY_LABEL[label])

    assert (result.returncode, result.stdout) == (1, "")
    assert_fail_line(result.stderr, label)
    assert repo.vault.read_bytes() == before


@pytest.mark.parametrize(
    "arrange",
    [
        pytest.param(make_unpublishable, id="unpublishable"),
        pytest.param(use_wrong_passphrase, id="wrong-passphrase"),
        # Conversion needs a confirmation that these two never ask for.
        pytest.param(
            lambda repo: repo.vault.write_text(plaintext(repo)), id="unencrypted"
        ),
    ],
)
@pytest.mark.parametrize("operation", ["set", "unset"])
def test_a_failed_set_or_unset_keeps_the_original_bytes(
    repo: VaultRepo, tmp_path: Path, operation: str, arrange: Arrange
) -> None:
    source = source_file(repo, tmp_path / "source")
    source_before = source.read_bytes()
    arrange(repo)
    before = repo.vault.read_bytes()
    arguments = (*SET, "--create") if operation == "set" else ("unset", "unrelated_scalar")

    result = repo.run(*arguments, cwd=tmp_path)

    assert (result.returncode, result.stdout) == (1, "")
    assert "Encrypt and replace" not in result.stderr
    assert repo.vault.read_bytes() == before
    assert source.read_bytes() == source_before


KEPT_LINES = [
    "---",
    "# operator note: rotate quarterly",
    "unrelated_scalar: keep-me  # inline comment",
    "# note about the quoted scalar",
    'quoted_scalar: "keep-me"',
    "unrelated_mapping:",
    "  nested: true",
    "",
    "# note about the block",
    "vault_block: |",
    "  block-line",
    "# note about the long value",
    "vault_long_value: long-token-" + "x" * 96,
]


@pytest.mark.parametrize(
    ("index", "removed"),
    [
        pytest.param(2, ["vault_removed: gone"], id="first-key"),
        pytest.param(4, ["vault_removed: gone  # removed note"], id="inline-comment"),
        pytest.param(4, ["vault_removed:", "  nested: gone"], id="removed-mapping"),
        pytest.param(8, ["vault_removed: gone"], id="previous-mapping"),
        pytest.param(12, ["vault_removed: |", "  gone"], id="block-scalars"),
        pytest.param(13, ["vault_removed: gone"], id="last-key"),
    ],
)
def test_unset_keeps_every_other_line(
    repo: VaultRepo, index: int, removed: list[str]
) -> None:
    repo.write("\n".join([*KEPT_LINES[:index], *removed, *KEPT_LINES[index:]]) + "\n")

    result = repo.run("unset", "vault_removed")

    assert result.returncode == 0, result.stderr
    assert (result.stdout, result.stderr) == ("unset vault_removed: PASS\n", "")
    assert repo.read() == "\n".join(KEPT_LINES) + "\n"


# --- diff and merge --------------------------------------------------------------


def commit(repo: VaultRepo, content: str) -> None:
    repo.write(content)
    repo.git("add", "inventory/vault.yml")
    result = repo.git("commit", "-q", "-m", "change")
    assert result.returncode == 0, result.stderr


def test_diff_names_the_keys_changed_since_a_commit(repo: VaultRepo) -> None:
    secret = repo.secret
    repo.git("init", "-q")
    commit(repo, f"kept: {secret}\nrotated: old-{secret}\ndropped: {secret}\n")
    commit(repo, f"kept: '{secret}'\nrotated: new-{secret}\nadded: {secret}\n")

    since_first = repo.run("diff", "HEAD~1")
    since_head = repo.run("diff")

    assert since_first.returncode == 0, since_first.stderr
    assert since_first.stdout.splitlines() == [
        "added: added", "removed: dropped", "changed: rotated"
    ]
    assert (since_head.returncode, since_head.stdout) == (0, "no key changes\n")


def test_diff_fails_without_two_readable_versions(repo: VaultRepo) -> None:
    repo.git("init", "-q")
    commit(repo, f"k: {repo.secret}\n")
    repo.write(f"k: [{repo.secret}\n")

    for reference in ("HEAD", "no-such-commit"):
        result = repo.run("diff", reference)

        assert (result.returncode, result.stdout) == (1, "")
        assert_fail_line(result.stderr, f"diff {reference}")


CONFLICT_MARKERS = b"<<<<<<< ours\n$ANSIBLE_VAULT;1.1;AES256\n=======\n>>>>>>> theirs\n"


def stage_conflict(repo: VaultRepo, *versions: str | bytes | None) -> None:
    """Record base, ours, and theirs as git's index stages 1, 2, and 3."""
    repo.git("init", "-q")
    entries = []
    for stage, version in enumerate(versions, start=1):
        if version is None:
            continue
        if isinstance(version, str):
            version = encrypt(version, repo.old_passphrase)
        blob = repo.git("hash-object", "-w", "--stdin", input=version.decode())
        entries.append(f"100644 {blob.stdout.strip()} {stage}\tinventory/vault.yml\n")
    staged = repo.git("update-index", "--index-info", input="".join(entries))
    assert staged.returncode == 0, staged.stderr
    repo.vault.write_bytes(CONFLICT_MARKERS)


def test_merge_takes_one_sided_and_identical_changes_and_keeps_our_presentation(
    repo: VaultRepo,
) -> None:
    ours = [
        "---",
        "# operator note",
        'requoted: "keep-me"',
        "single_quoted: 'keep-me'",
        "commented: keep-me  # inline comment",
        "theirs_changed: old",
        "theirs_removed: old",
        "ours_changed: new",
        "both_changed: new",
        "ours_added: new",
    ]
    stage_conflict(
        repo,
        'requoted: "keep-me"\nsingle_quoted: keep-me\ncommented: keep-me\n'
        "theirs_changed: old\ntheirs_removed: old\nours_changed: old\nboth_changed: old\n",
        "\n".join(ours) + "\n",
        "requoted: keep-me\nsingle_quoted: keep-me\ncommented: keep-me\n"
        "theirs_changed: new\nours_changed: old\nboth_changed: new\n"
        f"theirs_added: 'new-{repo.secret}'\n",
    )

    result = repo.run("merge")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "added: theirs_added", "changed: theirs_changed", "removed: theirs_removed",
        "merge: PASS",
    ]
    assert repo.read().splitlines() == [
        *ours[:5], "theirs_changed: new", *ours[7:], f"theirs_added: 'new-{repo.secret}'"
    ]


def test_merge_reports_that_theirs_brought_nothing(repo: VaultRepo) -> None:
    stage_conflict(repo, "k: v\n", "k: new\n", 'k: "v"\n')

    result = repo.run("merge")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["no key changes", "merge: PASS"]
    assert repo.mapping() == {"k": "new"}


def test_merge_names_every_conflict_and_writes_nothing(repo: VaultRepo) -> None:
    secret = repo.secret
    stage_conflict(
        repo,
        f"both: base-{secret}\nremoved: base-{secret}\nclean: base-{secret}\n",
        f"both: ours-{secret}\nremoved: ours-{secret}\nclean: base-{secret}\n",
        f"both: theirs-{secret}\nclean: theirs-{secret}\n",
    )

    result = repo.run("merge")

    assert result.returncode == 1
    assert result.stdout.splitlines() == ["conflict: both", "conflict: removed"]
    assert_fail_line(result.stderr, "merge")
    assert repo.vault.read_bytes() == CONFLICT_MARKERS


@pytest.mark.parametrize(
    "versions",
    [
        pytest.param((), id="not-in-conflict"),
        pytest.param((None, "k: v\n", "k: w\n"), id="missing-base"),
        pytest.param(
            ("k: v\n", "k: v\n", encrypt("k: w\n", "another passphrase")),
            id="other-passphrase",
        ),
        pytest.param(("k: v\n", "k: v\n", "- k\n"), id="not-a-mapping"),
    ],
)
def test_merge_refuses_without_a_complete_readable_conflict(
    repo: VaultRepo, versions: tuple[str | bytes | None, ...]
) -> None:
    stage_conflict(repo, *versions)

    result = repo.run("merge")

    assert (result.returncode, result.stdout) == (1, "")
    assert_fail_line(result.stderr, "merge")
    assert repo.vault.read_bytes() == CONFLICT_MARKERS


def test_merge_resolves_a_conflict_git_itself_made(repo: VaultRepo) -> None:
    shared = f"shared: {repo.secret}\n"
    repo.git("init", "-q", "-b", "main")
    commit(repo, shared)
    repo.git("checkout", "-q", "-b", "feature")
    commit(repo, shared + "from_feature: f\n")
    repo.git("checkout", "-q", "main")
    commit(repo, shared + "from_main: m\n")
    assert repo.git("merge", "-q", "feature").returncode != 0

    result = repo.run("merge")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["added: from_feature", "merge: PASS"]
    assert repo.mapping() == {
        "shared": repo.secret, "from_main": "m", "from_feature": "f"
    }


def test_merge_resolves_each_rebase_step_against_the_replayed_base(
    repo: VaultRepo,
) -> None:
    repo.git("init", "-q", "-b", "main")
    commit(repo, "shared: v1\n")
    repo.git("checkout", "-q", "-b", "feature")
    commit(repo, "shared: v1\nk: added\n")
    commit(repo, "shared: v1\n")
    repo.git("checkout", "-q", "main")
    commit(repo, "shared: v2\n")
    repo.git("checkout", "-q", "feature")

    # Both replayed commits conflict; the second must merge against the first
    # commit as its base, not the branch's merge-base, or k comes back.
    rebase = repo.git("rebase", "main")
    for _ in range(2):
        assert rebase.returncode != 0
        result = repo.run("merge")
        assert result.returncode == 0, result.stderr
        repo.git("add", "inventory/vault.yml")
        rebase = repo.git("rebase", "--continue")

    assert rebase.returncode == 0, rebase.stderr
    assert repo.mapping() == {"shared": "v2"}


# --- rotate ----------------------------------------------------------------------


def rotate(repo: VaultRepo, answer: str = "yes") -> tuple[int, str]:
    returncode, output = repo.run_tty(
        [("Type 'yes' to continue: ", f"{answer}\n")], "rotate"
    )
    assert repo.bitwarden()["notes"] not in output
    assert "session-token" not in output
    return returncode, output


def calls(repo: VaultRepo) -> list[list[str]]:
    return [event["argv"] for event in repo.events()]


def assert_rotated(repo: VaultRepo) -> None:
    """Bitwarden, the live file, and the vault agree on one new passphrase."""
    item = repo.bitwarden()
    new = item.pop("notes")
    assert item == BITWARDEN_ITEM
    assert new != repo.old_passphrase
    assert len(new) == 32
    assert repo.passphrase_file.read_text(encoding="utf-8").strip() == new
    assert repo.passphrase_file.stat().st_mode & 0o777 == 0o600
    assert repo.read() == plaintext(repo)


def assert_local_state_unrotated(repo: VaultRepo, ciphertext: bytes) -> None:
    assert repo.vault.read_bytes() == ciphertext
    assert repo.passphrase_file.read_text(encoding="utf-8").strip() == repo.old_passphrase


def test_rotate_dry_run_rehearses_without_reaching_outside(repo: VaultRepo) -> None:
    before = repo.vault.read_bytes()

    result = repo.run("rotate", "--dry-run")

    assert result.returncode == 0, result.stderr
    assert "rotate --dry-run: PASS" in result.stdout.splitlines()
    assert_local_state_unrotated(repo, before)
    assert repo.events() == []


def test_rotate_requires_a_typed_yes(repo: VaultRepo) -> None:
    before = repo.vault.read_bytes()

    returncode, output = rotate(repo, answer="y")

    assert returncode == 0, output
    assert "rotate: ABORTED" in output
    assert_local_state_unrotated(repo, before)
    assert repo.bitwarden()["notes"] == repo.old_passphrase


def test_rotate_publishes_only_after_a_verified_local_rekey(repo: VaultRepo) -> None:
    before = repo.vault.read_bytes()

    returncode, output = rotate(repo)

    assert returncode == 0, output
    assert_rotated(repo)
    # When Bitwarden changed, a vault that opens with the new passphrase existed.
    new = str(repo.bitwarden()["notes"])
    at_publish = [
        decrypt(path.read_bytes(), new)
        for path in (repo.state / "inventory-at-publish").iterdir()
    ]
    assert plaintext(repo) in at_publish
    # Only then was the live file regenerated, and nothing else was applied.
    apply = ["chezmoi", "apply", str(repo.passphrase_file)]
    assert [call for call in calls(repo) if call[0] == "chezmoi"] == [apply]
    publish = ["bw", "edit", "item", BITWARDEN_ITEM["id"]]
    assert calls(repo).index(publish) < calls(repo).index(apply)
    # Programs' arguments are visible to every user of the machine.
    assert new not in json.dumps(calls(repo))
    assert repo.secret not in json.dumps(calls(repo))

    [backup] = repo.passphrase_file.parent.glob("vault.yml.bak.*")
    assert backup.read_bytes() == before
    assert backup.stat().st_mode & 0o777 == 0o600
    assert str(backup) in output
    # The refresh reminder is copied from either place, so they must not drift.
    reminder = output.strip().splitlines()[-1].strip()
    assert reminder in BOOTSTRAP_NODE_DOC.read_text(encoding="utf-8").splitlines()


def test_rotate_unlocks_a_locked_bitwarden(repo: VaultRepo) -> None:
    repo.env["VAULT_TEST_BW"] = "locked"

    returncode, output = rotate(repo)

    assert returncode == 0, output
    assert_rotated(repo)


def test_rotate_ignores_names_in_the_environment_that_could_redirect_it(
    repo: VaultRepo, tmp_path: Path
) -> None:
    decoy = tmp_path / "decoy"
    repo.env.update(BW_ITEM="another-item", BW_FIELD="password")
    for name in ("VAULT_FILE", "LIVE_PASS_FILE", "ANSIBLE_VAULT_PASSWORD_FILE"):
        repo.env[name] = str(decoy)

    returncode, output = rotate(repo)

    assert returncode == 0, output
    assert_rotated(repo)
    assert not decoy.exists()


@pytest.mark.parametrize("bw", ["logged-out", "edit-fails"])
def test_rotate_changes_nothing_when_bitwarden_did_not_take_the_passphrase(
    repo: VaultRepo, bw: str
) -> None:
    before = repo.vault.read_bytes()
    repo.env["VAULT_TEST_BW"] = bw

    returncode, output = rotate(repo)

    assert returncode == 1, output
    assert_fail_line(output, "rotate")
    assert_local_state_unrotated(repo, before)
    assert repo.bitwarden()["notes"] == repo.old_passphrase
    assert not [call for call in calls(repo) if call[0] == "chezmoi"]


@bash_bug("a publish that did not report success is rolled back unasked")
@pytest.mark.parametrize("bw", ["fails-after-edit", "interrupted-after-edit"])
def test_rotate_keeps_the_vault_open_to_the_passphrase_bitwarden_took(
    repo: VaultRepo, bw: str
) -> None:
    repo.env["VAULT_TEST_BW"] = bw

    rotate(repo)

    new = str(repo.bitwarden()["notes"])
    assert new != repo.old_passphrase
    assert decrypt(repo.vault.read_bytes(), new) == plaintext(repo)


def test_rotate_keeps_the_local_pair_when_bitwarden_cannot_say_and_a_rerun_repairs(
    repo: VaultRepo,
) -> None:
    before = repo.vault.read_bytes()
    repo.env["VAULT_TEST_BW"] = "unreadable-after-edit"

    returncode, output = rotate(repo)

    assert returncode == 1, output
    assert_fail_line(output, "rotate")
    assert_local_state_unrotated(repo, before)

    del repo.env["VAULT_TEST_BW"]
    returncode, output = rotate(repo)

    assert returncode == 0, output
    assert_rotated(repo)


@pytest.mark.parametrize("chezmoi", ["fails", "changes-nothing"])
def test_rotate_writes_the_live_file_itself_when_chezmoi_did_not(
    repo: VaultRepo, chezmoi: str
) -> None:
    repo.env["VAULT_TEST_CHEZMOI"] = chezmoi

    returncode, output = rotate(repo)

    assert returncode == 1, output
    assert_fail_line(output, "rotate")
    assert_rotated(repo)


# --- where the passphrase comes from -----------------------------------------------


def test_inherited_vault_secret_sources_steer_neither_reads_nor_changes(
    repo: VaultRepo, tmp_path: Path
) -> None:
    source = source_file(repo, tmp_path / "source")
    decoy = source_file(repo, tmp_path / "decoy", b"decoy-passphrase\n")
    ran = tmp_path / "password-script-ran"
    script = tmp_path / "password-script"
    script.write_text(f"#!/bin/sh\n: > '{ran}'\necho script-passphrase\n")
    script.chmod(0o700)
    repo.env["ANSIBLE_VAULT_PASSWORD_FILE"] = str(decoy)
    repo.env["ANSIBLE_VAULT_IDENTITY_LIST"] = f"decoy@{decoy},script@{script}"

    check = repo.run("check")
    transfer = repo.run("set", "vault_new", "--from-file", str(source), "--create")

    assert check.returncode == 0, check.stdout
    assert transfer.returncode == 0, transfer.stderr
    assert repo.mapping()["vault_new"].encode() == source.read_bytes()
    assert not ran.exists()


def test_inherited_vault_secret_sources_cannot_rescue_a_wrong_live_passphrase(
    repo: VaultRepo, tmp_path: Path
) -> None:
    before = repo.vault.read_bytes()
    correct = source_file(repo, tmp_path / "correct", repo.old_passphrase.encode())
    use_wrong_passphrase(repo)
    repo.env["ANSIBLE_VAULT_PASSWORD_FILE"] = str(correct)
    repo.env["ANSIBLE_VAULT_IDENTITY_LIST"] = f"correct@{correct}"

    check = repo.run("check")
    rehearsal = repo.run("rotate", "--dry-run")

    assert "decryptability: FAIL" in check.stdout.splitlines()
    assert rehearsal.returncode == 1
    assert_fail_line(rehearsal.stderr, "rotate")
    # A rehearsal never touched the vault, so it must not claim to have repaired it.
    assert str(repo.vault) not in rehearsal.stderr
    assert "recovered (the vault" not in rehearsal.stderr
    assert repo.vault.read_bytes() == before
