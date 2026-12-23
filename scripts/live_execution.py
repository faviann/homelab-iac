"""Run one live playbook under the locks its operation class needs.

Both locks are tied to an open descriptor that the playbook inherits, so each
one ends when the last of this wrapper and its playbook exits, and nothing has
to clean up after a crash. The playbook inherits its caller's descriptors too:
homelab-deploy holds the bootstrap node's deploy lock on one.

- The machine-local lock is a flock on LOCK_FILE.
- The fleet lock is a flock on the Proxmox host, held over SSH by a `cat` that
  exits when its input ends. The playbook inherits the writing end.

Standard library only, on the system Python: a caller that cannot take the lock
must be refused before uv spends a download on this checkout's environment.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import select
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FLEET_STATE = Path.home() / ".ansible"
LOCK_FILE = FLEET_STATE / "homelab-iac-lifecycle.lock"
# Must match proxmox_api_host; a test pins it.
FLEET_LOCK_HOST = "proxmox.lan"
FLEET_LOCK_FILE = "/run/homelab-lifecycle.lock"
FLEET_HOLDER_FILE = "/run/homelab-lifecycle.holder"
FLEET_LOCK_TIMEOUT_SECONDS = 30
FLEET_RELEASE_TIMEOUT_SECONDS = 10

# lock class: (local lock mode, also takes the fleet lock)
LOCK_CLASSES = {
    "shared": (fcntl.LOCK_SH, False),
    "exclusive": (fcntl.LOCK_EX, True),
    "exclusive-local": (fcntl.LOCK_EX, False),
}
VAULT_FREE_PLAYBOOKS = {
    "playbooks/lab-connectivity.yml",
    "playbooks/add-ssh-keys-to-lxcs.yml",
    "playbooks/enroll-proxmox-host-ssh.yml",
    "playbooks/service-probe.yml",
}


def refuse(status: int, message: str) -> NoReturn:
    print(message, file=sys.stderr)
    raise SystemExit(status)


def hostname() -> str:
    """This control node's name, from the command the lifecycle's own skip compares."""
    return subprocess.check_output(["hostname"], text=True).strip()


def lock_holders() -> list[str]:
    """Name one process per worktree that holds the machine-local lock.

    The kernel knows the holders, including a playbook that outlived its wrapper
    and a plain `flock` that is not ours. A record written beside the lock could
    be stale. A process that only has the file open shows no FLOCK line.
    """
    lock = LOCK_FILE.stat()
    pids: dict[str, int] = {}
    for process in sorted(Path("/proc").glob("[0-9]*"), key=lambda path: int(path.name)):
        with contextlib.suppress(OSError):
            for descriptor in os.listdir(process / "fd"):
                if (
                    os.path.samestat(os.stat(process / "fd" / descriptor), lock)
                    and "FLOCK" in (process / "fdinfo" / descriptor).read_text()
                ):
                    pids.setdefault(os.readlink(process / "cwd"), int(process.name))
    return [f"pid={pid} worktree={worktree}" for worktree, pid in pids.items()]


@contextlib.contextmanager
def machine_lock(mode: int) -> Iterator[None]:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("a") as lock:
        try:
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            holders = lock_holders() or ["a process that has since finished or is not visible here"]
            refuse(
                75,
                f"Another machine-local live operation holds {LOCK_FILE}:\n" + "\n".join(holders),
            )
        os.set_inheritable(lock.fileno(), True)
        yield


def await_fleet_lock(ssh: subprocess.Popen[bytes]) -> None:
    output = b""
    while not output.endswith(b"acquired\n"):
        if not select.select([ssh.stdout], [], [], FLEET_LOCK_TIMEOUT_SECONDS)[0]:
            reason = f"no answer within {FLEET_LOCK_TIMEOUT_SECONDS}s"
            break
        chunk = ssh.stdout.read(4096)
        if not chunk:
            lines = output.decode(errors="replace").splitlines()
            if ssh.wait() == 75:
                holder = lines[-1] if lines else "an unrecorded holder"
                refuse(
                    3,
                    "Deferred by busy checks:\n"
                    f"proxmox: busy (a lifecycle run from {holder} is in flight); "
                    "this run not started",
                )
            reason = lines[-1] if lines else f"ssh exited {ssh.returncode}"
            break
        output += chunk
    else:
        return
    if any(text in reason for text in ("Host key", "HOST IDENTIFICATION", "Permission denied")):
        reason += "; run ./recover.sh proxmox-host-ssh"
    refuse(1, f"proxmox: lock check failed ({reason}); this run not started")


def ignore_stop_signals() -> None:
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)


@contextlib.contextmanager
def fleet_lock() -> Iterator[None]:
    holder = f"{hostname()} pid {os.getpid()} since {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
    remote = (
        f"flock --nonblock --conflict-exit-code 75 {FLEET_LOCK_FILE}"
        f""" sh -c 'echo "$1" >{FLEET_HOLDER_FILE}; echo acquired; exec cat >/dev/null' sh '{holder}'"""
        f" || {{ s=$?; cat {FLEET_HOLDER_FILE} 2>/dev/null; exit $s; }}"
    )
    # Popen closes every other descriptor in the child, so a hung ssh cannot keep
    # the machine-local lock. Ctrl-C and `systemctl stop` signal ssh along with the
    # playbook. ssh leaves an ignored signal ignored, so the lock outlasts the
    # playbook's cleanup.
    ssh = subprocess.Popen(
        [
            "ssh", "-F", "none", "-i", str(FLEET_STATE / "ssh/proxmox_lxc"), "-p", "22",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={FLEET_STATE / 'known_hosts'}",
            "-o", "IdentitiesOnly=yes", "-o", "PreferredAuthentications=publickey",
            "-o", "AddressFamily=inet", "-o", "LogLevel=ERROR",
            f"root@{FLEET_LOCK_HOST}", remote,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
        preexec_fn=ignore_stop_signals,
    )
    try:
        try:
            await_fleet_lock(ssh)
        except BaseException:
            ssh.kill()
            raise
        os.set_inheritable(ssh.stdin.fileno(), True)
        yield
    finally:
        ssh.stdin.close()
        # Waiting means the lock is free once this command returns. Past the
        # timeout, either the connection is dead or a playbook that lost its uv
        # still runs. That playbook needs the lock, so ssh is left alone.
        with contextlib.suppress(subprocess.TimeoutExpired):
            ssh.wait(timeout=FLEET_RELEASE_TIMEOUT_SECONDS)


def playbook_environment(playbook: str) -> dict[str, str]:
    environment = {**os.environ, "HOMELAB_IAC_LIFECYCLE_WRAPPER": "1"}
    password_file = FLEET_STATE / "vault-pass"
    if playbook in VAULT_FREE_PLAYBOOKS:
        environment.pop("ANSIBLE_VAULT_PASSWORD_FILE", None)
        environment.pop("ANSIBLE_VAULT_IDENTITY_LIST", None)
    elif not environment.get("ANSIBLE_VAULT_PASSWORD_FILE") and password_file.is_file():
        environment["ANSIBLE_VAULT_PASSWORD_FILE"] = str(password_file)
    return environment


def run_live_playbook(
    command: str, lock_class: str, playbook: str, arguments: Sequence[str]
) -> int:
    """Return 0, or the failure's status. Exits instead when the run cannot start."""
    if shutil.which("uv") is None:
        refuse(
            1,
            f"{command}: uv not found on PATH\n"
            "uv is a machine prerequisite this repository does not install.\n"
            "Install uv (https://docs.astral.sh/uv/getting-started/installation/), then retry.",
        )
    lock_mode, takes_fleet_lock = LOCK_CLASSES[lock_class]
    os.chdir(PROJECT_ROOT)
    try:
        with (
            machine_lock(lock_mode),
            fleet_lock() if takes_fleet_lock else contextlib.nullcontext(),
        ):
            # Ctrl-C reaches the children too. Without a handler, `call` would
            # kill them a quarter of a second later, in the middle of cleanup.
            signal.signal(signal.SIGINT, lambda *_: None)
            status = subprocess.call(
                ["uv", "run", "--locked", "python", "-m", "scripts.live_dependencies",
                 "--playbook", playbook],
                close_fds=False,
            )
            if status:
                return status if status > 0 else 128 - status
            print(f"Running Ansible playbook through uv: {playbook}\n{'─' * 40}", flush=True)
            failed = subprocess.call(
                ["uv", "run", "--locked", "ansible-playbook", playbook, *arguments],
                env=playbook_environment(playbook),
                close_fds=False,
            )
            return 1 if failed else 0
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    command, lock_class, playbook, *arguments = sys.argv[1:]
    raise SystemExit(run_live_playbook(command, lock_class, playbook, arguments))
