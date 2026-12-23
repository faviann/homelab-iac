# Command policy

Six Bash commands are the supported interface to this repository for
contributors, operators, and agents. This document records their grammar, the
rules for changing them, the raw commands that remain permitted, and the limits
of what the guards enforce.

## Commands

| Command | Operation | Lock | Agent use |
| --- | --- | --- | --- |
| `./setup.sh` | `sync` | none | yes |
| | `upgrade <package>...` | none | yes |
| `./vault.sh` | `check` | none | yes |
| | `diff [<git-ref>]` | none | yes |
| | `set <key> --from-file <path> --create\|--replace [--strip-final-newline]` | none | on explicit request |
| | `unset <key>` | none | on explicit request |
| | `merge` | none | yes |
| | `rotate --dry-run` | none | yes |
| | `configure`, `edit`, `rotate` | none | human-only |
| `./validate.sh` | *(default)* comprehensive handoff | none | yes |
| | `lint` | none | yes |
| | `lifecycle [--full] [--only <launcher.py>]... [--fail-fast]` | none | yes |
| | `tests [<target>...]` | none | yes |
| `./inspect.sh` | `credentials`, `containers` | shared | yes |
| | `connectivity [--limit <targets>]`, `plan [--limit <targets>]` | shared | yes |
| | `probe <https-url>...` | shared | yes |
| | `journey <https-url>...` | shared | yes |
| | `vars <host>`, `vars --graph` | none | yes |
| `./recover.sh` | `ssh-keys [--limit <targets>]` | exclusive | human-only |
| | `proxmox-host-ssh` | exclusive-local | human-only |
| `./run.sh` | *(default)* `full`, `provision`, `configure` | exclusive | yes |
| | any form with `--check` | shared | yes |

`./run.sh` options: `--limit <targets>` (Ansible limit grammar), `--check`,
`--stack <name>`, `--include-controller`, `--interrupt-busy`, and `-v`, `-vv`,
or `-vvv`. `--interrupt-busy` skips every declared busy check, so busy stacks
and their hosts are interrupted as if no check were declared. It does not skip
the fleet lock (ADR-0024).
`--include-controller` targets the host the run is on, and `./run.sh` rejects
it together with `--interrupt-busy`, so a run with `--interrupt-busy` never
targets its own control node. Every command answers `--help` with its
operations.

A human-only operation prompts at a terminal, changes the vault, or enrolls
trust on managed infrastructure, so a person runs it. "On explicit request"
means an agent runs it only when a person asks for that change.

`./vault.sh merge` changes the vault, but agents may run it: it only
recombines values already committed, so no secret enters or leaves the vault.
It resolves a conflicted `inventory/vault.yml` from git's index versions and
fails without writing when any top-level key conflicts. The caller stages the
result.

The `none` lock class means that `./vault.sh` takes none of the live locks. A
`./vault.sh` operation that changes the vault locks the vault of its own
checkout from its first read until it publishes. A second change started
meanwhile exits `1` and changes nothing.

### Grammar

```text
./<command>.sh [operation] [options] [-- ansible-arguments]
```

`./run.sh` and `./validate.sh` default to their most common operation.
`./setup.sh`, `./vault.sh`, `./inspect.sh`, and `./recover.sh` require an
operation. None of them has a consequential default.

Only `./run.sh` accepts low-level arguments, and only after `--`. Those
arguments cannot change target selection, lifecycle intent, check mode, the
lock, or the wrapper marker. `./run.sh` rejects them as invalid usage. Nor can
they set `proxmox_skip_self` or `lxc_busy_check_override`, which the wrapper
owns: `./run.sh` rejects any argument that names either, and passes its own
values after the passthrough, so they win over any passthrough value,
`-e @file` included.

Two statuses are guaranteed across all six commands. A command that rejects
its own grammar, such as an unknown operation or option or a missing
operation, exits `2` before it does any work. A live operation exits `75` when
another live operation holds the lock. The live operations are every
`./run.sh` and `./recover.sh` form and every `./inspect.sh` operation except
`vars`, which reads only local inventory, takes no lock, and never returns
`75`. `0` means success.

`./run.sh` also exits `3` when the playbook succeeded but a busy check deferred
at least one stack, along with that host's host-side reconciliation, Docker
and NVIDIA runtime configuration, package upgrade, and reboot. A host can also
declare a busy probe, which defers those host steps without its stacks. The
workstation does: it is busy while an agent is mid-turn or a run holds its
lifecycle lock. `3` means "deferred, not failed": run it again later. A run
that includes its own control node always defers that host's steps, because
they run only from the other control node. That is the rule, not a busy
answer, so it does not make the run exit `3`; `./run.sh` notes it instead. A failed run exits `1` even when it
also deferred something. See
[stacks/README.md](../stacks/README.md#busy-checks).

An exclusive operation also exits `3`, before anything runs, while another
exclusive operation on any control node holds the fleet lock. It prints
`proxmox: busy (a lifecycle run from <holder> is in flight); this run not started`
under the same header. When it cannot reach or trust the Proxmox host, it
prints `proxmox: lock check failed (<reason>); this run not started` and exits
`1`. See [The lock](#the-lock).

Every other non-zero status is a failure, and its value depends on the
command. Some operations pass the status of the tool they run through
unchanged:

| Command | Failure statuses |
| --- | --- |
| `./setup.sh`, `./vault.sh` | `1` |
| `./run.sh`, `./recover.sh`, live `./inspect.sh` operations | `1` when the playbook fails. A dependency reconciliation failure passes its own status through, usually `1`. |
| `./inspect.sh vars` | `1` |
| `./validate.sh lint` | `ansible-lint`'s status, for example `2` when it finds violations |
| `./validate.sh lifecycle` | `1` when a launcher fails |
| `./validate.sh tests` | pytest's status: `1` for failed tests, `4` for a target pytest cannot load, and `5` when no test was collected |
| `./validate.sh` | lint's status when lint fails, otherwise pytest's. Lifecycle launchers run as part of the tests. |
| any `./validate.sh` form | `130`, `143` or `129` when stopped by Ctrl-C, `SIGTERM` or a closed terminal |

So a `2` from `./validate.sh` does not always mean invalid usage. Read stderr:
wrapper usage errors name the command and point to `--help`.

The no-argument `./validate.sh`, `lint`, and `tests` first install every
collection pinned in `collections/requirements.yml` that is not already at its
pin. When that fails, for example because Galaxy is unreachable, the command
exits `1` with the reconciliation error before any gate starts.

The stable interface is the documented names, operations, options, exit
status, safety guarantees, and explicit output formats. Terminal prose is for
people and can change.

### The lock

Live operations, meaning every `./run.sh` and `./recover.sh` form and every
`./inspect.sh` operation except `vars`, take one machine-local lock at
`~/.ansible/homelab-iac-lifecycle.lock`. Mutating operations take it
exclusively. Audited read-only operations take it shared, so reads can overlap
each other but never a mutation. A live operation that cannot take the lock
stops at once with status `75`. There is no wait mode. The message names the
holding process and its working directory, which for a live operation is its
worktree. The kernel supplies both, so the message also names a playbook that
outlived its wrapper and a holder that took the lock directly, such as the
stack-rename `flock` below.

The lock covers every worktree on one machine. Its path is under `$HOME`, so a
run with a different home directory takes a different lock. ADR-0009 records
the split.

The `exclusive` class also takes the fleet lock, which coordinates every
control node, the bootstrap node included. After it takes the machine-local
lock, the operation holds `/run/homelab-lifecycle.lock` on the Proxmox host
over an SSH session with the fleet key until `ansible-playbook` exits. The
holder writes `<hostname> pid <pid> since <utc>` to
`/run/homelab-lifecycle.holder` there. A signal to the wrapper alone, such as
`kill -9 <pid>`, does not release the fleet lock while `ansible-playbook`
runs. Neither does Ctrl-C or `systemctl stop`: the lock ends when the playbook
has exited, its cleanup included. A playbook that hangs while it stops keeps
the lock, and runs on every control node exit `3` until it ends. A second
Ctrl-C ends it. The `exclusive-local` class takes only the machine-local lock, because `./recover.sh proxmox-host-ssh` enrolls
the trust the fleet lock needs (ADR-0024).

The lock gates whether a live run may start and is held for its duration.
Inside one admitted lifecycle run, `playbooks/lifecycle-lxcs.yml` executes
targeted LXCs one at a time (`serial: 1`). The first execution failure sets a
run-local fail-fast latch, and every later target in that run reports
`not_executed` without acting. The latch never coordinates separate runs, and
no supported command executes targets concurrently.

## Changing the command set

**A seventh command** needs a distinct safety boundary, availability
requirement, or operator purpose. Related work goes into an existing command
as an operation or option.

**A live operation** is one row in `scripts/live_operations.py`. The row holds
its playbook, lock class, options, and what it consumes.

**The internal-call rule.** A script may call `uv run --locked <tool>` directly
if and only if that call contacts no managed host. Anything that contacts a
managed host goes through `scripts/live_execution.py`, which owns the lock,
the wrapper marker, dependency reconciliation, and the playbook call.

## Raw commands

A raw command is any command other than the six that does work they exist to
govern. That means running Ansible, `uv`, `pytest`, or a repository script
directly, or acting on the Proxmox host, its API, or a managed LXC outside the
six commands, through `ssh`, `pct`, `docker`, `curl`, or any other client.
Local tooling on the control node that touches none of these, such as `git`, `rg`, or
`tail` on a local log, is not a raw command.

When a supported command owns an operation, tracked guidance uses that
command. For example, `./inspect.sh credentials` owns Proxmox API
reachability, so guidance does not teach a `curl` against the API. A raw
command is documented only for a bounded purpose that no supported operation
owns.

Agent use of a documented raw command is a separate decision:

- Guidance must explicitly permit agent use. Silence means human-only.
- An agent cannot approve its own exception.
- A live bypass needs a person's approval for the exact operation and scope.
  Read-only intent does not waive this.
- Approval given in a conversation covers one operation when it names the
  target, purpose, allowed effects, and relevant safeguards. It expires with
  the task and is not precedent for later work.
- A standing permission is valid only when it is recorded below with all six
  fields.

### Standing permissions

#### Read-only SSH diagnosis of a named host

- **Trigger:** a request to diagnose a named or clearly implied LXC or the
  Proxmox host, where no `./inspect.sh` operation answers the question.
- **Audience:** agents and people.
- **Scope:** the named host only.

  ```bash
  ssh -o AddressFamily=inet -o StrictHostKeyChecking=accept-new \
    -l root -i ~/.ansible/ssh/proxmox_lxc <host> '<read-only command>'
  ```

  `accept-new` records a host missing from `known_hosts` instead of prompting,
  which a command without a terminal cannot answer. A changed host key still
  fails: report it to a person, never clear it with `ssh-keygen -R`. IPv4 keeps
  a dead target from falling back to this machine, as in `ansible.cfg`.

  The same rule holds for Ansible runs, which check host keys strictly. Each
  run pins every running guest it targets through Proxmox, in the guest's own
  `~/.ansible/known_hosts.<name>-<port>`. The Proxmox host-key anchor is in
  `~/.ansible/known_hosts`, and `./recover.sh proxmox-host-ssh` alone replaces
  it. A guest that fails on a host-key mismatch, or a Proxmox key that differs
  from the anchor, goes to a person. Never edit, clear, or delete these files,
  and never turn host-key checking off.

- **Boundary:** observational. Non-secret files, logs, processes, memory,
  disks, networking, and service state may be inspected without asking for
  each observation. No file edits, service restarts, package installs, process
  kills, or container changes, and no `docker compose` operations other than
  reads such as `ps` and `logs`.
- **Sensitive output:** do not read or print secrets. This covers `.env`
  files, container environment from `docker inspect`, vault material, and
  private keys. Filter log output that can carry tokens. A masked value from
  `./inspect.sh vars` is not a secret. That exemption covers that one command
  and its documented mask only.
- **Escalation:** when diagnosis needs a mutation, use `./run.sh` or
  `./recover.sh`, or get a person's approval for that exact operation. A host
  the request did not name or clearly imply needs the same approval.

#### Runs from the bootstrap node

- **Trigger:** a person's explicit request for an interrupting workstation run,
  a rebuild, or recovery of an unreachable workstation; or the nightly deploy,
  started by its timer, which needs no request.
- **Audience:** agents on explicit request, and people. Agents never start the
  nightly deploy unit; a person may start it for verification or recovery.
- **Scope:** the bootstrap node, through its deploy units: the two
  workstation units with `--limit workstation` only, as written in
  [the recipe](bootstrap-node.md#the-recipe), and `nightly-deploy@<ref>`,
  which targets every LXC but the bootstrap node and never passes
  `--interrupt-busy`, as written in
  [the nightly deploy](bootstrap-node.md#the-nightly-deploy).
  Reading a run's journal on the node is part of the same permission.
- **Boundary:** mutating. The deploy lock on the node serializes deploys. Each
  deploy's run holds the fleet lock, so a mutating run an agent starts on the
  workstation while a deploy is in flight exits `3` before anything runs, and
  a deploy started during a run from any control node defers the same way
  (ADR-0024).
- **Sensitive output:** the journal only, never secrets.
- **Escalation:** a failed run goes to a person with the journal excerpt. Do
  not retry it.

#### Proxmox-host manual key injection

- **Trigger:** `./recover.sh ssh-keys` cannot run at all. For example, the
  control node itself is broken.
- **Audience:** human-only. It is a last resort.
- **Scope:** one container VMID, run on the Proxmox host through `pct exec`, as
  written in [ssh-key-management.md](ssh-key-management.md).
- **Boundary:** mutating. It appends one public key to the container's
  `/root/.ssh/authorized_keys`. It runs outside both lifecycle locks, so
  nothing serializes it against a lifecycle run.
- **Sensitive output:** only the public key moves. Never paste a private key.
- **Escalation:** when `./recover.sh ssh-keys` can run, use it instead.

#### Breaking a stranded fleet lock

- **Trigger:** every exclusive run reports
  `proxmox: busy (a lifecycle run from <holder> is in flight)`, and the holder
  named in `/run/homelab-lifecycle.holder` on the Proxmox host no longer runs.
  For example, its control node lost power or was suspended.
- **Audience:** human-only.
- **Scope:** the Proxmox host. Run `fuser -k /run/homelab-lifecycle.lock`
  there.
- **Boundary:** mutating. It kills the process that holds the fleet lock, so
  the next exclusive run can take it. If the holder still runs, its run
  continues without the lock.
- **Sensitive output:** none.
- **Escalation:** without this step, the lock frees itself within about 7875
  seconds of the holder vanishing (ADR-0024).

#### Stack-rename remote mutation

- **Trigger:** an explicit request to rename a repository-managed stack,
  handled by the `rename-stack` skill.
- **Audience:** agents after the skill's second approval gate, and people.
- **Scope:** one stack folder on one named host, as written in
  `.agents/skills/rename-stack/SKILL.md`.
- **Boundary:** mutating. It stops the old stack, moves its folder in place,
  and changes ownership. Precondition: no live operation holds the lock. Take
  the lock first, then run the SSH command while holding it, so that no live
  operation can start during the move:

  ```bash
  (
    flock --exclusive --nonblock 9 ||
      { echo "lifecycle lock held: nothing ran" >&2; exit 75; }
    ssh -o AddressFamily=inet -o StrictHostKeyChecking=accept-new \
      -l root -i ~/.ansible/ssh/proxmox_lxc <host> '<rename commands>'
  ) 9>>~/.ansible/homelab-iac-lifecycle.lock
  ```

  The message tells the two failures apart. The status does not, because the
  remote commands can return any status, including `75`.

  - `lifecycle lock held: nothing ran` means a live operation holds the lock
    and SSH never started. Wait for that operation to finish, then run the
    block again.
  - Any other non-zero status comes from SSH or the remote commands, and the
    move may be partial. Do not retry. Follow the escalation below.

  While the move runs, a live operation started on this machine exits `75`.
  The lock is machine-local, so it does not cover a
  run from another control node.
- **Sensitive output:** as for SSH diagnosis.
- **Escalation:** a stack the skill refuses (foundational, OIDC-coupled, or
  with named volumes) needs a dedicated migration that a person plans. A
  failure after SSH starts goes to a person with the command output. Read-only
  SSH diagnosis may establish which of the old and new folders exist, but
  repairing a partial move needs that person's approval.

#### Proxmox RAM report

- **Trigger:** a question about Proxmox host memory, ZFS ARC, or guest memory,
  handled by the `proxmox-ram-usage` skill.
- **Audience:** agents and people.
- **Scope:** the Proxmox host.

  ```bash
  bash .agents/skills/proxmox-ram-usage/proxmox-ram-report.sh
  ```

- **Boundary:** observational. The script reads `/proc`, cgroups, `pvesh`, and
  `ps`.
- **Sensitive output:** none expected. Do not add reads of guest files or
  process environments.
- **Escalation:** when SSH fails, report that live data was not collected. Do
  not infer an answer from stale values.

#### Vendor compose sync

- **Trigger:** resyncing a vendored `compose.yaml` with upstream, as written in
  [stacks/README.md](../stacks/README.md#vendor-stacks). Renovate runs the same
  script as a post-upgrade task when it bumps a vendor pin.
- **Audience:** agents and people.
- **Scope:** one vendored `compose.yaml` in the local checkout. It contacts no
  managed host.

  ```bash
  sh scripts/vendor-sync.sh stacks/<host>/<stack>/compose.yaml
  ```

- **Boundary:** it downloads the URL on the file's first line and rewrites that
  file. It changes nothing else.
- **Sensitive output:** none. The marker URL is public.
- **Escalation:** a download failure leaves the file unchanged. Report it
  rather than editing the vendored file by hand.

#### Artifact render check

- **Trigger:** an agent has published to artifact-server and checks how the
  artifact renders, as written in
  [docs/artifact-server.md](artifact-server.md#agent-workflow).
- **Audience:** agents and people.
- **Scope:** one artifact, through artifact-server's public HTTPS API and its
  content domain. It contacts no managed host directly.

  ```bash
  ~/.agents/skills/publish-artifact/scripts/render-check.sh <artifact-id>
  ```

- **Boundary:** it opens a content session and loads the artifact in a local
  headless browser. It changes nothing on the server.
- **Sensitive output:** none. The API key and the bootstrap token never appear
  in the report.
- **Escalation:** a content-session error or a crash before the report means
  the check did not run. Report that, not a pass.

## Superseded forms

| Superseded form | Replacement |
| --- | --- |
| `./run.sh -e stack_filter=<stack>` | `./run.sh --stack <stack>` |
| `./run.sh -e proxmox_skip_self=false` | `./run.sh --include-controller` |
| any other `./run.sh -e <var>=<value>` | `./run.sh -- -e <var>=<value>` |
| `--tags validation` | `./inspect.sh plan` |
| `--tags provision` | `./run.sh provision` |
| `--tags bootstrap` | `./recover.sh proxmox-host-ssh` |
| `ansible-playbook` on a repository playbook | the operation that runs it |
| `ansible -m ping` | `./inspect.sh connectivity` |
| a `curl` `GET` against a routed service URL | `./inspect.sh probe <https-url>` |
| a signed-in `curl` or browser session against a routed service URL | `./inspect.sh journey <https-url>...`, signed in as `verify-agent` |
| `ansible-inventory --host <host>` | `./inspect.sh vars <host>` |
| `ansible-inventory --list` | none. The whole-inventory dump was removed; `./inspect.sh vars <host>` shows one host |
| `ansible-inventory --graph` | `./inspect.sh vars --graph` |
| `ansible-vault encrypt` | `./vault.sh configure`, which creates the vault |
| `ansible-vault edit` | `./vault.sh edit` |
| `ansible-vault view` | `./vault.sh check`, which verifies the vault, or `./vault.sh diff`, which names changed keys. No operation prints decrypted contents |
| `ansible-lint` | `./validate.sh lint` |
| `uv lock --upgrade-package <package>` | `./setup.sh upgrade <package>...` |
| a `*_launcher.py` file run with `python` | `./validate.sh lifecycle [--full] [--only <launcher.py>]... [--fail-fast]` |
| `pytest`, `python -m unittest`, or a test file run with `python` | `./validate.sh tests [<target>...]` |
| `python -c "import proxmoxer, requests"` | none. `./setup.sh sync` repairs the environment it only probed |
| `./configure-vault.sh` | `./vault.sh configure` |
| `./rotate-vault-passphrase.sh` | `./vault.sh rotate` |
| bare `./setup.sh`, `./setup.sh bootstrap` | none. Each command owns its prerequisites (ADR-0011) |
| `ansible-galaxy collection install`, `collection list`, `role install` | none. Live commands and `./validate.sh` reconcile what they consume |

When editing tracked guidance, review command examples against this table and
use the supported command for each operation it owns. In a documented
`./run.sh` invocation, place `-e` and `--extra-vars` after `--`; never place
`--tags` before `--`. The wrapper also rejects `--tags` after `--`, so use a
named operation instead. Record intentional raw-command exceptions under
Standing permissions above. This is a review rule for prose, not an automated
text scan. Validation tests the `./run.sh` grammar, which rejects low-level
options before `--`.

## Recorded boundaries

These are known limits, not defects waiting for a fix.

- The enforcement tests catch only someone who runs `./validate.sh`.
  `AGENTS.md` requires that run before handoff for any change that is not
  docs-only, and nothing enforces anything outside it. The wrapper marker is the same kind of guard. It stops accidents,
  not intent.
- `./inspect.sh vars` masks a value that contains a vault value only when that
  vault value has 8 characters or more. A shorter secret can print inside a
  different variable (ADR-0010).
- A secret written into a plain group or host variable file is not a vault
  value, so `./inspect.sh vars` does not mask it.
- A vault key without the `vault_` prefix escapes the name rule.
- A lifecycle launcher run directly, outside `./validate.sh` and pytest, does
  not get the fixture inventory and vault password (ADR-0008).
- A playbook is detected as live when a play targets something other than
  `localhost` or when it imports the Proxmox-host layer. A control-node-only
  playbook that delegates to the Proxmox host without importing that layer is
  not detected.
- A control node that vanishes without closing its SSH session, through a
  power loss, a network drop, or a suspend, strands the fleet lock for up to
  about 7875 seconds. A client suspended longer resumes its run without the
  fleet lock (ADR-0024).
- `./inspect.sh journey` redacts only cookie values of 8 characters or more
  from its lines, so a shorter cookie value can print. It mints its app
  password with the Authentik bootstrap token from the vault, so it is exactly
  as protected as the vault passphrase file on the control node.
- `./validate.sh` requires three host tools and installs none of them. The
  `debian-13-standard` template the `workstation` guest uses ships the first two.
  - `/usr/sbin/sshd` (Debian package `openssh-server`). The Proxmox trust
    regression starts an unprivileged `sshd` on `127.0.0.1` so that the real
    `ssh` client decides trust.
  - `/usr/sbin/nft` (Debian package `nftables`). The origin firewall regression
    loads its ruleset in an unprivileged network namespace.
  - `npx`, with network access on its first run. The Renovate rule test runs
    Renovate at the deployed version.
- `./validate.sh` needs no machine-local secret, so a build server can now run
  it after a checkout, a `uv` install, and those three tools. None exists yet
  (#200).
