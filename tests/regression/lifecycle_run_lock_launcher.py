#!/usr/bin/env python3
"""Regression for the lifecycle wrapper's locks and marker guard."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import chdir, contextmanager, suppress
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from ansible_test_helper import ansible_playbook_command, fake_proxmox_ssh


REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER = REPO_ROOT / "run.sh"
LOCK_RELATIVE_PATH = Path(".ansible/homelab-iac-lifecycle.lock")
ANSIBLE_PLAYBOOK = ansible_playbook_command(supplies_own_inventory=True)
FIXTURE_COLLECTIONS = (
    REPO_ROOT
    / "tests/regression/fixtures/lxc_lifecycle_facade_assets/collections"
)
CONTROL_NODE = "fixture-control-node"
BOOTSTRAP_HOSTNAME = yaml.safe_load(
    (REPO_ROOT / "inventory/host_vars/bootstrap.yml").read_text(encoding="utf-8")
)["proxmox_lxc_overrides"]["hostname"]
PROXMOX_API_HOST = yaml.safe_load(
    (REPO_ROOT / "inventory/group_vars/all/proxmox.yml").read_text(encoding="utf-8")
)["proxmox_api_host"]
FLEET_LOCK = "homelab-lifecycle.lock"
FLEET_HOLDER = "homelab-lifecycle.holder"
HOLDER_RECORD = re.compile(r"^(\S+) pid (\d+) since \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def make_fake_uv(bin_dir: Path) -> None:
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        """#!/usr/bin/env python3
import json
import os
import signal
import sys
from pathlib import Path

arguments = sys.argv[1:]
with open(os.environ["LIFECYCLE_TEST_CAPTURE"] + ".uv-calls", "a", encoding="utf-8") as calls:
    calls.write(" ".join(arguments) + "\\n")

# Hangs while stopping, until a second signal.
def hold():
    stop_signals = {signal.SIGINT, signal.SIGTERM}
    signal.pthread_sigmask(signal.SIG_BLOCK, stop_signals)
    print("holding", flush=True)
    signal.sigwait(stop_signals)
    print("cleaning up", flush=True)
    signal.sigwait(stop_signals)
    raise SystemExit(130)

mode = os.environ["LIFECYCLE_TEST_MODE"]
if "ansible-playbook" not in arguments:
    if mode == "hold-reconcile":
        hold()
    raise SystemExit(0)

capture = Path(os.environ["LIFECYCLE_TEST_CAPTURE"])
capture.write_text(json.dumps({
    "argv": arguments,
    "marker": os.environ.get("HOMELAB_IAC_LIFECYCLE_WRAPPER"),
    "pid": os.getpid(),
}), encoding="utf-8")

if mode == "hold":
    hold()
if mode == "fail":
    raise SystemExit(42)
""",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)


def wrapper_environment(
    temp_root: Path,
    *,
    mode: str = "success",
    hostname: str = CONTROL_NODE,
    proxmox: str = "free",
) -> dict[str, str]:
    home = temp_root / "home"
    bin_dir = temp_root / "bin"
    home.mkdir()
    bin_dir.mkdir()
    make_fake_uv(bin_dir)
    fake_hostname = bin_dir / "hostname"
    fake_hostname.write_text(f"#!/bin/sh\necho {hostname}\n", encoding="utf-8")
    fake_hostname.chmod(0o755)
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "PATH": f"{bin_dir}:{env['PATH']}",
            "LIFECYCLE_TEST_CAPTURE": str(temp_root / "capture.json"),
            "LIFECYCLE_TEST_MODE": mode,
            **fake_proxmox_ssh(bin_dir, temp_root / "proxmox-run", proxmox),
        }
    )
    return env


def lock_is_free(lock_path: Path, *, wait: float = 0) -> bool:
    command = ["flock", "--exclusive", "--wait", str(wait), str(lock_path), "true"]
    return subprocess.run(command, check=False).returncode == 0


def local_lock(env: dict[str, str]) -> Path:
    return Path(env["HOME"]) / LOCK_RELATIVE_PATH


def fleet_lock(env: dict[str, str]) -> Path:
    return Path(env["FAKE_SSH_FLEET_DIR"]) / FLEET_LOCK


@contextmanager
def holding_run(
    env: dict[str, str], *arguments: str, mode: str = "hold", pass_fds: tuple[int, ...] = ()
) -> Iterator[subprocess.Popen[str]]:
    """A wrapper whose child holds its locks until it is signalled."""
    wrapper = subprocess.Popen(
        [str(RUNNER), *arguments],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**env, "LIFECYCLE_TEST_MODE": mode},
        pass_fds=pass_fds,
        start_new_session=True,
    )
    try:
        for line in wrapper.stdout:
            if line == "holding\n":
                break
        else:
            raise AssertionError(f"the wrapper never reached {mode}")
        yield wrapper
    finally:
        with suppress(ProcessLookupError):
            os.killpg(wrapper.pid, signal.SIGKILL)
        wrapper.communicate()


def playbook_pid(env: dict[str, str]) -> int:
    return json.loads(Path(env["LIFECYCLE_TEST_CAPTURE"]).read_text(encoding="utf-8"))["pid"]


def fleet_holder(env: dict[str, str]) -> str:
    return (Path(env["FAKE_SSH_FLEET_DIR"]) / FLEET_HOLDER).read_text(encoding="utf-8").strip()


def run_wrapper(env: dict[str, str], *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(RUNNER), *arguments],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )


def assert_prerequisite_plays_survive_lifecycle_limits() -> None:
    for wrapper_arguments, expected_host in (
        (("--limit", "collie"), "collie"),
        (("--include-controller",), CONTROL_NODE),
    ):
        with tempfile.TemporaryDirectory(prefix="lifecycle-prerequisite-limit-") as temp_dir:
            temp_root = Path(temp_dir)
            env = wrapper_environment(temp_root)
            wrapper_result = run_wrapper(env, *wrapper_arguments)
            capture = json.loads(
                (temp_root / "capture.json").read_text(encoding="utf-8")
            )
            inventory = temp_root / "inventory.yml"
            inventory.write_text(
                f"""---
all:
  children:
    lxcs:
      hosts:
        collie:
        {CONTROL_NODE}:
""",
                encoding="utf-8",
            )
            list_result = subprocess.run(
                [
                    *ANSIBLE_PLAYBOOK,
                    *capture["argv"][3:],
                    "--list-hosts",
                    "-i",
                    str(inventory),
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "ANSIBLE_COLLECTIONS_PATH": str(FIXTURE_COLLECTIONS),
                },
                timeout=30,
            )
            output = f"{list_result.stdout}\n{list_result.stderr}"
            for play_name in (
                "Verify control node prerequisites",
                "Verify Proxmox host SSH access",
            ):
                play_start = output.rfind(play_name)
                play_end = output.find("\n  play #", play_start + 1)
                play_output = output[play_start : play_end if play_end >= 0 else None]
                if (
                    wrapper_result.returncode != 0
                    or list_result.returncode != 0
                    or play_start < 0
                    or "hosts (1):" not in play_output
                    or expected_host not in play_output
                ):
                    raise AssertionError(
                        f"{play_name!r} lost {expected_host!r} under {wrapper_arguments!r}:\n"
                        f"{output}"
                    )


def assert_fleet_lease_serializes_every_control_node() -> None:
    other_holder = "laptop pid 4242 since 2026-10-30T01:02:03Z"
    deferral = (
        "Deferred by busy checks:\n"
        f"proxmox: busy (a lifecycle run from {other_holder} is in flight); "
        "this run not started\n"
    )
    unreachable = (
        "proxmox: lock check failed (ssh: connect to host proxmox.lan port 22: "
        "No route to host); this run not started\n"
    )
    untrusted = (
        "proxmox: lock check failed (Host key verification failed.; "
        "run ./recover.sh proxmox-host-ssh); this run not started\n"
    )
    cases = (
        # hostname, Proxmox answers as, arguments, lock held by another node,
        # expected status, expected stderr, the lease is asked for
        ("workstation", "free", (), False, 0, "", True),
        (BOOTSTRAP_HOSTNAME, "free", (), False, 0, "", True),
        ("laptop-test", "free", (), False, 0, "", True),
        ("workstation", "free", (), True, 3, deferral, True),
        ("workstation", "free", ("--check",), True, 0, "", False),
        ("workstation", "unreachable", (), False, 1, unreachable, True),
        ("workstation", "untrusted", (), False, 1, untrusted, True),
    )
    for hostname, proxmox, arguments, held, expected_status, expected_stderr, leased in cases:
        with tempfile.TemporaryDirectory(prefix="lifecycle-wrapper-fleet-") as temp_dir:
            temp_root = Path(temp_dir)
            env = wrapper_environment(temp_root, hostname=hostname, proxmox=proxmox)
            fleet_dir = Path(env["FAKE_SSH_FLEET_DIR"])
            with (fleet_dir / FLEET_LOCK).open("a", encoding="utf-8") as other_node:
                if held:
                    fcntl.flock(other_node, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    (fleet_dir / FLEET_HOLDER).write_text(f"{other_holder}\n", encoding="utf-8")
                proc = run_wrapper(env, *arguments)
            ran = expected_status == 0
            ssh_argv = Path(env["FAKE_SSH_ARGV"])
            if (
                proc.returncode != expected_status
                or proc.stderr != expected_stderr
                or ssh_argv.exists() != leased
                or (temp_root / "capture.json.uv-calls").exists() != ran
                or (temp_root / "capture.json").exists() != ran
                or not lock_is_free(fleet_lock(env))
            ):
                raise AssertionError(
                    f"{hostname} with Proxmox {proxmox}, held={held} and {arguments!r} did not "
                    f"exit {expected_status}, leased={leased}, playbook ran={ran}: "
                    f"returncode={proc.returncode} leased={ssh_argv.exists()}\n"
                    f"{proc.stdout}\n{proc.stderr}"
                )
            if not leased:
                continue
            if ran:
                record = HOLDER_RECORD.match(fleet_holder(env))
                if record is None or record.group(1) != hostname:
                    raise AssertionError(
                        "the lease did not record this run as '<hostname> pid <pid> since <utc>': "
                        f"{fleet_holder(env)!r}"
                    )
            argv = ssh_argv.read_text(encoding="utf-8").splitlines()
            options = {
                "BatchMode=yes",
                "ConnectTimeout=10",
                "StrictHostKeyChecking=accept-new",
                f"UserKnownHostsFile={env['HOME']}/.ansible/known_hosts",
                "IdentitiesOnly=yes",
                "PreferredAuthentications=publickey",
                "AddressFamily=inet",
                "LogLevel=ERROR",
            }
            if (
                argv[:2] != ["-F", "none"]
                or argv[argv.index("-i") + 1] != f"{env['HOME']}/.ansible/ssh/proxmox_lxc"
                or argv[argv.index("-p") + 1] != "22"
                or not options <= set(argv)
                or argv[-2] != f"root@{PROXMOX_API_HOST}"
                or f"/run/{FLEET_LOCK}" not in argv[-1]
            ):
                raise AssertionError(
                    "the lease did not use the lifecycle's own Proxmox trust probe "
                    f"against proxmox_api_host:\n{argv!r}"
                )


def assert_lock_class_follows_operation_class() -> None:
    cases = (
        (fcntl.LOCK_SH, (), 75),
        (fcntl.LOCK_SH, ("--check",), 0),
        (fcntl.LOCK_EX, ("--check",), 75),
    )
    for held_class, arguments, expected_returncode in cases:
        with tempfile.TemporaryDirectory(prefix="lifecycle-wrapper-lock-class-") as temp_dir:
            temp_root = Path(temp_dir)
            env = wrapper_environment(temp_root)
            local_lock(env).parent.mkdir(parents=True)
            with local_lock(env).open("w", encoding="utf-8") as lock_file:
                fcntl.flock(lock_file, held_class | fcntl.LOCK_NB)
                # Away from the contender's directory, so that it cannot hide behind this holder.
                with chdir(temp_root):
                    proc = run_wrapper(env, *arguments)
            refused = expected_returncode == 75
            named = proc.stderr.endswith(f".lock:\npid={os.getpid()} worktree={temp_root}\n")
            if (
                proc.returncode != expected_returncode
                or named != refused
                or (temp_root / "capture.json").exists() == refused
            ):
                raise AssertionError(
                    f"wrong lock behavior for {arguments!r} with held class {held_class}: "
                    f"returned {proc.returncode}, expected {expected_returncode}\n"
                    f"{proc.stdout}\n{proc.stderr}"
                )


def assert_playbook_failure_is_normalized_and_releases_the_locks() -> None:
    with tempfile.TemporaryDirectory(prefix="lifecycle-wrapper-failure-") as temp_dir:
        env = wrapper_environment(Path(temp_dir), mode="fail")
        proc = run_wrapper(env)
        if (
            proc.returncode != 1
            or not lock_is_free(local_lock(env))
            or not lock_is_free(fleet_lock(env))
        ):
            raise AssertionError(
                f"a failed playbook did not exit 1 and release both locks: {proc.returncode}\n"
                f"{proc.stdout}\n{proc.stderr}"
            )


def assert_contention_names_the_remaining_shared_holder() -> None:
    with tempfile.TemporaryDirectory(prefix="lifecycle-wrapper-shared-holders-") as temp_dir:
        temp_root = Path(temp_dir)
        env = wrapper_environment(temp_root)
        with holding_run(env, "--check") as wrapper:
            other_env = {**env, "LIFECYCLE_TEST_CAPTURE": str(temp_root / "other.json")}
            overlapping = run_wrapper(other_env, "--check")
            contender = run_wrapper(other_env)
            named = {
                f"pid={pid} worktree={REPO_ROOT}\n" for pid in (wrapper.pid, playbook_pid(env))
            }
            if (
                overlapping.returncode != 0
                or contender.returncode != 75
                or not any(contender.stderr.endswith(name) for name in named)
            ):
                raise AssertionError(
                    "readers did not overlap, or contention did not name the one still running:\n"
                    f"{overlapping.returncode} {overlapping.stderr}\n"
                    f"{contender.returncode} {contender.stderr}"
                )


def assert_a_stopping_run_keeps_its_locks_until_its_child_exits() -> None:
    cases = (
        # what holds, how the run is stopped, the wrapper's status
        ("hold-reconcile", signal.SIGINT, 130),
        ("hold", signal.SIGINT, 1),
        # As `systemctl stop` does, this ends the wrapper before its playbook.
        ("hold", signal.SIGTERM, -signal.SIGTERM),
    )
    for mode, stop_signal, expected_status in cases:
        with tempfile.TemporaryDirectory(prefix="lifecycle-wrapper-interrupt-") as temp_dir:
            temp_root = Path(temp_dir)
            env = wrapper_environment(temp_root)
            contender_env = {**env, "LIFECYCLE_TEST_CAPTURE": str(temp_root / "contender.json")}
            with holding_run(env, mode=mode) as wrapper:
                os.killpg(wrapper.pid, stop_signal)
                if wrapper.stdout.readline() != "cleaning up\n":
                    raise AssertionError(f"{mode} did not start its cleanup on {stop_signal!r}")
                this_machine = run_wrapper(contender_env)
                other_machine = run_wrapper({**contender_env, "HOME": str(temp_root)})
                # A second Ctrl-C ends a child that hangs while stopping.
                os.killpg(wrapper.pid, signal.SIGINT)
                output, _ = wrapper.communicate(timeout=10)
                if (this_machine.returncode, other_machine.returncode) != (75, 3):
                    raise AssertionError(
                        f"a run started while {mode} was stopping on {stop_signal!r} was not "
                        f"refused:\n{this_machine.returncode} {this_machine.stderr}\n"
                        f"{other_machine.returncode} {other_machine.stderr}"
                    )
                if (
                    wrapper.returncode != expected_status
                    or not lock_is_free(local_lock(env), wait=10)
                    or not lock_is_free(fleet_lock(env), wait=10)
                ):
                    raise AssertionError(
                        f"{mode} stopped by {stop_signal!r} left a lock held or exited "
                        f"{wrapper.returncode}:\n{output}"
                    )


def assert_wrapper_crash_keeps_child_locks() -> None:
    with tempfile.TemporaryDirectory(prefix="lifecycle-wrapper-crash-") as temp_dir:
        env = wrapper_environment(Path(temp_dir))
        # As homelab-deploy does, the caller leaves its own lock open for the run.
        deploy_lock = Path(temp_dir) / "deploy.lock"
        deploy = deploy_lock.open("a")
        fcntl.flock(deploy, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with holding_run(env, pass_fds=(deploy.fileno(),)) as wrapper:
            deploy.close()
            child_pid = playbook_pid(env)
            wrapper.kill()
            wrapper.wait(timeout=10)
            contender = run_wrapper(env)
            if (
                contender.returncode != 75
                or f"pid={child_pid} worktree={REPO_ROOT}" not in contender.stderr
            ):
                raise AssertionError(
                    "the running playbook did not keep the local lock and get named:\n"
                    f"{contender.returncode} {contender.stderr}"
                )
            if lock_is_free(fleet_lock(env)):
                raise AssertionError("the fleet lock was released under a running playbook")
            if lock_is_free(deploy_lock):
                raise AssertionError("the caller's deploy lock was released under a running playbook")
            holder = fleet_holder(env)
            if not holder.startswith(f"{CONTROL_NODE} pid {wrapper.pid} since "):
                raise AssertionError(f"fleet holder does not name the killed wrapper: {holder!r}")
            os.kill(child_pid, signal.SIGKILL)
            if not lock_is_free(local_lock(env), wait=10) or not lock_is_free(
                fleet_lock(env), wait=10
            ):
                raise AssertionError("a lock outlived the playbook")


def assert_direct_lifecycle_run_is_rejected() -> None:
    with tempfile.TemporaryDirectory(prefix="lifecycle-marker-guard-") as temp_dir:
        temp_root = Path(temp_dir)
        inventory = temp_root / "inventory.ini"
        vault = temp_root / "vault-pass"
        inventory.write_text("[local]\nlocalhost ansible_connection=local\n", encoding="utf-8")
        vault.write_text("unused-fixture-placeholder\n", encoding="utf-8")
        env = os.environ.copy()
        env.pop("HOMELAB_IAC_LIFECYCLE_WRAPPER", None)
        env["ANSIBLE_INVENTORY"] = str(inventory)
        env["ANSIBLE_VAULT_PASSWORD_FILE"] = str(vault)
        env["ANSIBLE_COLLECTIONS_PATH"] = str(FIXTURE_COLLECTIONS)
        proc = subprocess.run(
            [*ANSIBLE_PLAYBOOK, "site.yml"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        output = f"{proc.stdout}\n{proc.stderr}"
        if (
            proc.returncode == 0
            or "./run.sh" not in output
            or "Check for uv-managed control node virtual environment" in output
            or "TASK [infrastructure/proxmox_host_bootstrap" in output
        ):
            raise AssertionError(f"direct lifecycle run was not rejected first:\n{output}")


def main() -> int:
    try:
        assert_prerequisite_plays_survive_lifecycle_limits()
        assert_fleet_lease_serializes_every_control_node()
        assert_lock_class_follows_operation_class()
        assert_playbook_failure_is_normalized_and_releases_the_locks()
        assert_contention_names_the_remaining_shared_holder()
        assert_a_stopping_run_keeps_its_locks_until_its_child_exits()
        assert_wrapper_crash_keeps_child_locks()
        assert_direct_lifecycle_run_is_rejected()
    except (AssertionError, subprocess.TimeoutExpired) as error:
        print(error, file=sys.stderr)
        return 1
    print("ok: lifecycle wrapper serializes lifecycle mutation on this machine and across control nodes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
