"""Each live operation reconciles what it consumes, and nothing else."""

from __future__ import annotations

import configparser
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from ansible_test_helper import fake_proxmox_ssh, write_fleet_key  # noqa: E402

from scripts import live_dependencies  # noqa: E402
from scripts.live_dependencies import (  # noqa: E402
    COLLECTIONS_PATH,
    FLEET_KEY_CREATION,
    ROLES_PATH,
    SSH_CONTROL_PATH_PARENT,
    DependencyReconciliationError,
    reconcile,
)
from scripts.live_operations import OPERATIONS, LiveOperation  # noqa: E402

NEEDS_COLLECTION = LiveOperation("fixture.yml", "shared", collections=("community.proxmox",))
NEEDS_ROLE = LiveOperation("fixture.yml", "shared", roles=("geerlingguy.docker",))
NEEDS_SSH = LiveOperation("fixture.yml", "shared", uses_ssh=True)

# Stands in for `uv run --locked ansible-galaxy`, given the sources `pins` declares.
# GALAXY_INSTALLS_VERSION lets a test stage an installer that reports success while
# leaving the wrong version.
FAKE_UV = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

arguments = sys.argv[4:]
with Path(os.environ["GALAXY_LOG"]).open("a", encoding="utf-8") as log:
    log.write(" ".join(arguments) + "\\n")

if os.environ.get("GALAXY_EXIT"):
    raise SystemExit(int(os.environ["GALAXY_EXIT"]))

install_path = Path(arguments[arguments.index("-p") + 1])
spec = next(argument for argument in arguments[2:] if not argument.startswith("-"))
if arguments[0] == "collection":
    assert "--no-deps" in arguments, "resolving dependencies contacts Galaxy"
    name, version = spec.split(",")[0].split("/")[-2:]
    version = os.environ.get("GALAXY_INSTALLS_VERSION", version)
    namespace, collection = name.split(".", 1)
    manifest = install_path / "ansible_collections" / namespace / collection
    manifest.mkdir(parents=True, exist_ok=True)
    (manifest / "MANIFEST.json").write_text(
        json.dumps({"collection_info": {"version": version}}), encoding="utf-8"
    )
else:
    _, declared, name = spec.split(",")
    version = os.environ.get("GALAXY_INSTALLS_VERSION", declared)
    meta = install_path / name / "meta"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / ".galaxy_install_info").write_text(
        f"version: {version}\\n", encoding="utf-8"
    )
"""

# Records every uv invocation, and runs the real reconciler when asked for one.
RECORDING_UV = """#!/usr/bin/env python3
import json
import os
import sys
arguments = sys.argv[1:]
with open(os.environ["UV_RECORD"], "a", encoding="utf-8") as record:
    record.write(json.dumps([arguments[2:], os.environ.get("ANSIBLE_VAULT_PASSWORD_FILE")]) + "\\n")
if "scripts.live_dependencies" in arguments:
    os.execv(sys.executable, [sys.executable, *arguments[arguments.index("python") + 1:]])
"""


def declared(relative: str, key: str) -> dict[str, str]:
    document = yaml.safe_load((REPO_ROOT / relative).read_text(encoding="utf-8"))
    return {entry["name"]: str(entry["version"]) for entry in document[key]}


def write_executable(path: Path, source: str) -> None:
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def fixture_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    project_root = tmp_path / "project"
    (project_root / "collections").mkdir(parents=True)
    (project_root / "requirements").mkdir()

    fixture_bin = tmp_path / "bin"
    fixture_bin.mkdir()
    write_executable(fixture_bin / "uv", FAKE_UV)

    monkeypatch.setenv("PATH", f"{fixture_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GALAXY_LOG", str(tmp_path / "galaxy.log"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return project_root


def pins(versions: dict[str, str]) -> list[dict[str, str]]:
    return [
        {
            "name": name,
            "version": version,
            "source": f"git+https://git.invalid/{name}/{version},commit-of-{version}",
        }
        for name, version in versions.items()
    ]


def declare(project_root: Path, collections: dict[str, str], roles: dict[str, str]) -> None:
    (project_root / "collections" / "requirements.yml").write_text(
        yaml.safe_dump({"collections": pins(collections)}),
        encoding="utf-8",
    )
    (project_root / "requirements" / "roles.yml").write_text(
        yaml.safe_dump({"roles": pins(roles)}),
        encoding="utf-8",
    )


def install_collection(project_root: Path, name: str, version: str) -> None:
    namespace, collection = name.split(".", 1)
    manifest = (
        project_root / "collections" / "ansible_collections" / namespace / collection
    )
    manifest.mkdir(parents=True)
    (manifest / "MANIFEST.json").write_text(
        json.dumps({"collection_info": {"version": version}}), encoding="utf-8"
    )


def installed_collection(project_root: Path, name: str) -> str | None:
    namespace, collection = name.split(".", 1)
    manifest = (
        project_root
        / "collections"
        / "ansible_collections"
        / namespace
        / collection
        / "MANIFEST.json"
    )
    if not manifest.is_file():
        return None
    return json.loads(manifest.read_text(encoding="utf-8"))["collection_info"]["version"]


def installed_role(project_root: Path, name: str) -> str | None:
    install_info = project_root / ".ansible" / "roles" / name / "meta" / ".galaxy_install_info"
    if not install_info.is_file():
        return None
    return str(yaml.safe_load(install_info.read_text(encoding="utf-8"))["version"])


def galaxy_installed() -> list[str]:
    log = Path(os.environ["GALAXY_LOG"])
    if not log.exists():
        return []
    # "<kind> install git+https://git.invalid/<name>/<version>,<commit> ..."
    calls = [line.split() for line in log.read_text().splitlines()]
    return [f"{kind} {spec.split('/')[3]}" for kind, _, spec, *_ in calls]


def test_every_row_names_a_playbook_and_exactly_pinned_dependencies() -> None:
    """A name the declarations do not pin fails every live run."""
    collections = declared("collections/requirements.yml", "collections")
    roles = declared("requirements/roles.yml", "roles")
    for rows in OPERATIONS.values():
        for operation in rows.values():
            assert (REPO_ROOT / operation.playbook).is_file()
            assert set(operation.collections) <= set(collections)
            assert set(operation.roles) <= set(roles)


CONFIGURE = [
    "collection ansible.posix",
    "collection community.docker",
    "collection community.library_inventory_filtering_v1",
    "collection community.proxmox",
    "role geerlingguy.docker",
]
PLAN = ["collection community.proxmox"]


@pytest.mark.parametrize(
    ("command", "name", "installs", "needs_fleet_key"),
    [
        ("run.sh", "full", CONFIGURE, True),
        ("run.sh", "provision", PLAN, True),
        ("run.sh", "configure", CONFIGURE, True),
        ("inspect.sh", "credentials", [], False),
        ("inspect.sh", "connectivity", [], True),
        ("inspect.sh", "containers", [], False),
        ("inspect.sh", "plan", PLAN, True),
        ("inspect.sh", "probe", [], False),
        ("inspect.sh", "journey", [], False),
        ("recover.sh", "proxmox-host-ssh", [], True),
        ("recover.sh", "ssh-keys", [], True),
    ],
)
def test_each_operation_reconciles_what_its_playbook_consumes_and_no_more(
    fixture_project: Path, command: str, name: str, installs: list[str], needs_fleet_key: bool
) -> None:
    """Shared declarations are not a shared contract: other pins never take part."""
    declare(
        fixture_project,
        {
            **{spec.split()[1]: "1.0.0" for spec in CONFIGURE[:-1]},
            "community.crypto": "1.0.0",
        },
        {"geerlingguy.docker": "1.0.0", "example.unused": "1.0.0"},
    )

    try:
        reconcile(OPERATIONS[command][name], project_root=fixture_project)
    except DependencyReconciliationError as error:
        assert needs_fleet_key and "which is absent" in str(error)
    else:
        assert not needs_fleet_key
    assert galaxy_installed() == installs


def test_repository_paths_match_the_normal_ansible_configuration() -> None:
    config = configparser.ConfigParser(interpolation=None)
    config.read(REPO_ROOT / "ansible.cfg", encoding="utf-8")

    assert config.get("defaults", "collections_path") == str(COLLECTIONS_PATH)
    assert config.get("defaults", "roles_path").split(os.pathsep)[-1] == str(
        ROLES_PATH
    )
    assert Path(config.get("ssh_connection", "control_path")).parent == (
        SSH_CONTROL_PATH_PARENT
    )


@pytest.mark.parametrize("installed", [None, "1.6.0"])
def test_a_missing_or_drifting_collection_is_installed_at_the_declared_version(
    fixture_project: Path, installed: str | None
) -> None:
    declare(fixture_project, {"community.proxmox": "2.0.0"}, {})
    if installed:
        install_collection(fixture_project, "community.proxmox", installed)

    reconcile(NEEDS_COLLECTION, project_root=fixture_project)

    assert installed_collection(fixture_project, "community.proxmox") == "2.0.0"


def test_matching_consumed_collection_costs_no_install(fixture_project: Path) -> None:
    declare(fixture_project, {"community.proxmox": "2.0.0"}, {})
    install_collection(fixture_project, "community.proxmox", "2.0.0")

    reconcile(NEEDS_COLLECTION, project_root=fixture_project)

    assert galaxy_installed() == []


def test_install_that_leaves_the_wrong_version_fails_naming_the_playbook(
    fixture_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declare(fixture_project, {"community.proxmox": "2.0.0"}, {})
    monkeypatch.setenv("GALAXY_INSTALLS_VERSION", "1.6.0")

    with pytest.raises(DependencyReconciliationError) as failure:
        reconcile(NEEDS_COLLECTION, project_root=fixture_project)

    message = str(failure.value)
    assert "fixture.yml" in message
    assert "community.proxmox 2.0.0" in message
    assert "1.6.0" in message


def test_failing_installer_fails_naming_the_playbook(
    fixture_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declare(fixture_project, {"community.proxmox": "2.0.0"}, {})
    monkeypatch.setenv("GALAXY_EXIT", "3")

    with pytest.raises(DependencyReconciliationError) as failure:
        reconcile(NEEDS_COLLECTION, project_root=fixture_project)

    assert "fixture.yml" in str(failure.value)
    assert "community.proxmox 2.0.0" in str(failure.value)


def test_consumed_but_undeclared_collection_fails_clearly(
    fixture_project: Path,
) -> None:
    declare(fixture_project, {}, {})

    with pytest.raises(DependencyReconciliationError) as failure:
        reconcile(NEEDS_COLLECTION, project_root=fixture_project)

    message = str(failure.value)
    assert "fixture.yml" in message
    assert "community.proxmox" in message
    assert "collections/requirements.yml" in message
    assert galaxy_installed() == []


def test_consumed_but_undeclared_role_fails_clearly(fixture_project: Path) -> None:
    declare(fixture_project, {}, {})

    with pytest.raises(DependencyReconciliationError) as failure:
        reconcile(NEEDS_ROLE, project_root=fixture_project)

    message = str(failure.value)
    assert "fixture.yml" in message
    assert "geerlingguy.docker" in message
    assert "requirements/roles.yml" in message


def test_consumed_external_role_is_reconciled_and_verified(
    fixture_project: Path,
) -> None:
    declare(fixture_project, {}, {"geerlingguy.docker": "7.9.0"})

    reconcile(NEEDS_ROLE, project_root=fixture_project)

    assert installed_role(fixture_project, "geerlingguy.docker") == "commit-of-7.9.0"


def test_ssh_operation_creates_the_control_path_parent_without_the_dependency_lock(
    fixture_project: Path, tmp_path: Path
) -> None:
    write_fleet_key(tmp_path / "home")
    # A directory in its place fails any attempt to open the lock.
    (fixture_project / ".ansible/dependencies.lock").mkdir(parents=True)

    reconcile(NEEDS_SSH, project_root=fixture_project)

    control_path_parent = fixture_project / ".ansible" / "cp"
    assert control_path_parent.stat().st_mode & 0o777 == 0o700


def test_documented_first_fleet_key_works_from_a_fresh_home(
    fixture_project: Path, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    home.mkdir()

    assert live_dependencies.main(["--playbook", "playbooks/lab-connectivity.yml"]) == 1
    assert "which is absent" in capfd.readouterr().err
    assert list(home.iterdir()) == []

    subprocess.run(
        ["bash", "-c", FLEET_KEY_CREATION],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )

    reconcile(NEEDS_SSH, project_root=fixture_project)


def stage_fleet_key(home: Path, state: str) -> None:
    if state == "absent":
        return
    if state == "encrypted":
        write_fleet_key(home, passphrase="fixture-passphrase")
        return
    declared = Path(f"{write_fleet_key(home)}.pub")
    if state == "mismatched":
        unrelated = write_fleet_key(home, name="unrelated")
        declared.write_bytes(Path(f"{unrelated}.pub").read_bytes())
    elif state == "extra-key":
        unrelated = write_fleet_key(home, name="unrelated")
        declared.write_text(
            declared.read_text(encoding="utf-8")
            + Path(f"{unrelated}.pub").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    elif state == "recommented":
        key_type, material = declared.read_text(encoding="utf-8").split()[:2]
        declared.write_text(f"{key_type} {material} operator@elsewhere\n\n", encoding="utf-8")


# One run of the real command per lock class, each refused by the lock it must not share.
@pytest.mark.parametrize(
    ("command", "refused_by", "playbook", "reads_vault", "asks_proxmox"),
    [
        (["inspect.sh", "connectivity", "--limit", "a b"], fcntl.LOCK_EX,
         "playbooks/lab-connectivity.yml", False, False),
        (["inspect.sh", "credentials"], fcntl.LOCK_EX,
         "playbooks/validate-credentials.yml", True, False),
        (["recover.sh", "ssh-keys", "--limit", "a b"], fcntl.LOCK_SH,
         "playbooks/add-ssh-keys-to-lxcs.yml", False, True),
        (["recover.sh", "proxmox-host-ssh"], fcntl.LOCK_SH,
         "playbooks/enroll-proxmox-host-ssh.yml", False, False),
    ],
)
def test_the_lock_comes_before_reconciliation_and_reconciliation_before_ansible(
    tmp_path: Path,
    command: list[str],
    refused_by: int,
    playbook: str,
    reads_vault: bool,
    asks_proxmox: bool,
) -> None:
    write_fleet_key(tmp_path)
    vault_password = tmp_path / ".ansible/vault-pass"
    vault_password.touch()
    write_executable(tmp_path / "uv", RECORDING_UV)
    record = tmp_path / "uv-invocations.jsonl"
    environment = {
        **os.environ,
        **fake_proxmox_ssh(tmp_path, tmp_path / "proxmox-run"),
        "ANSIBLE_VAULT_PASSWORD_FILE": "",
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "UV_RECORD": str(record),
    }

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [REPO_ROOT / command[0], *command[1:]], env=environment, capture_output=True, text=True
        )

    with (tmp_path / ".ansible/homelab-iac-lifecycle.lock").open("a") as holder:
        fcntl.flock(holder, refused_by)
        refused = run()
    assert refused.returncode == 75
    assert f"pid={os.getpid()} worktree={os.getcwd()}" in refused.stderr
    assert not record.exists()

    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    reconciled, played = map(json.loads, record.read_text(encoding="utf-8").splitlines())
    assert reconciled[0] == ["python", "-m", "scripts.live_dependencies", "--playbook", playbook]
    assert played[0][: len(command)] == ["ansible-playbook", playbook, *command[2:]]
    assert Path(environment["FAKE_SSH_ARGV"]).exists() == asks_proxmox
    assert played[1] == (str(vault_password) if reads_vault else None)


@pytest.mark.parametrize(
    ("fleet_key", "condition"),
    [
        ("present", ""),
        ("recommented", ""),
        ("absent", "is absent"),
        ("mismatched", "is inconsistent"),
        ("extra-key", "is inconsistent"),
    ],
)
def test_ssh_operation_requires_a_consistent_fleet_key(
    fixture_project: Path,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    fleet_key: str,
    condition: str,
) -> None:
    home = tmp_path / "home"
    stage_fleet_key(home, fleet_key)

    if not condition:
        reconcile(NEEDS_SSH, project_root=fixture_project)
        return

    with pytest.raises(DependencyReconciliationError) as failure:
        reconcile(NEEDS_SSH, project_root=fixture_project)
    output = "".join([str(failure.value), *capfd.readouterr()])
    assert condition in output
    assert "fleet-key problem" in output
    assert "not a managed-host trust failure" in output
    contradicting = {"is absent": "is inconsistent", "is inconsistent": "is absent"}
    assert contradicting[condition] not in output
    assert "PRIVATE KEY" not in output
    public_key = home / ".ansible/ssh/proxmox_lxc.pub"
    if public_key.exists():
        assert public_key.read_text(encoding="utf-8").split()[1] not in output


def test_fleet_key_check_never_prompts_for_a_passphrase(
    fixture_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """An encrypted key must fail, not reach for an interactive prompt.

    Without a controlling tty, ssh-keygen falls back to reading the closed
    stdin and fails anyway, so forcing askpass is what makes a regression to
    an interactive form observable here.
    """
    stage_fleet_key(tmp_path / "home", "encrypted")
    askpass_log = tmp_path / "askpass.log"
    askpass = tmp_path / "askpass.sh"
    write_executable(
        askpass, f"#!/bin/bash\necho invoked >> {askpass_log}\necho fixture-passphrase\n"
    )
    monkeypatch.setenv("SSH_ASKPASS", str(askpass))
    monkeypatch.setenv("SSH_ASKPASS_REQUIRE", "force")
    monkeypatch.setenv("DISPLAY", ":0")

    with pytest.raises(DependencyReconciliationError) as failure:
        reconcile(NEEDS_SSH, project_root=fixture_project)

    assert "is inconsistent" in str(failure.value)
    assert not askpass_log.exists(), askpass_log.read_text(encoding="utf-8")
    assert "fixture-passphrase" not in "".join([str(failure.value), *capfd.readouterr()])
