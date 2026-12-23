# lxc_stack_sync

## Deployment report

`lxc_docker_env_deployment_report` is initialized before stack-source discovery,
then published after reconciliation with exactly these fields:

| Field | Diagnostic use |
|-------|----------------|
| `changed` | Indicates whether managed assets, materialization, quarantine, network/stack startup, or a service recreate reported a change; a converged apply reports `false`. |
| `discovered_stacks` | Lists the desired stacks selected for reconciliation, after any `stack_filter` and without stacks a busy check deferred, so an operator can verify the run's scope. |
| `quarantined_stacks` | Identifies stale stacks moved into quarantine for operator investigation or recovery. |
| `skipped_stacks` | Identifies discovered Compose projects whose startup was skipped, including command skips in check mode or projects outside the selected scope. |
| `recreated_services` | Lists each service recreated because a tracked file changed after its container last started, as `{stack, service, files}`. |

The initial shape is `changed: false` with empty lists for the other fields,
including when the per-host source is absent. Failures continue to surface as
Ansible task failures; this report does not catch them or replace their diagnostics.

Directory creation versus modification and network/startup classifications are
not published. Prerequisite directory observations remain necessary to reject
non-directory paths and preserve metadata on existing directories.

## Restart on Change

[stacks/README.md](../../../../stacks/README.md#restart-on-change) holds the contract.

## Selection

`tasks/discover.yml` decides once which stacks a run touches. Every directory
directly under the host's source folder is a stack, and `docker-agents` is one
where it is enabled. `stack_filter` narrows the run to one stack, and a stack
deferred by a busy check is left out. A source file belongs to the stack named
by its first path component. A file directly under the host folder, or a hidden
folder there, belongs to no stack and does not deploy.

A deployed stack is stale when neither the source nor `docker-agents` accounts
for it, whatever this run's scope. A run with `stack_filter` quarantines nothing.
When the source folder is missing, a deployed stack fails the run instead. A
source that is not a folder, or holds a folder or regular file the control node
cannot read, always fails the run, even when that file would not deploy.

## Compose Declarations

`tasks/materialize.yml` renders the templates, then reads `x-prereq-dirs` and
`x-managed-files` from every Compose file, before it writes anything:

- Relative paths are resolved from the Compose file's deployed directory. When two entries name one path, the first wins.
- `x-prereq-dirs` paths are created with Docker user ownership and mode `0755` only when absent; existing directory metadata is preserved. Paths covered by `path_ownership_overrides` are left to those.
- Synced files use matching `x-managed-files` metadata during their single render or copy; undeclared files use shared ownership and mode `0644`.
- Managed files that are not repository-synced are created empty when absent and keep their declared metadata enforced without truncating existing content.

### Template Render Context

Every stack template is rendered exactly once, by the task "Render planned stack templates". The Compose declarations are read from that result, and materialization writes it, so validation and the written file cannot disagree. A template sees:

- `item`: its source entry, with `source_path`, `dest_path`, `relative_path`, and `stack_name`
- `stack_name`: the stack's top-level directory name
- `stack_vars`: `lxc_docker_env_stack_vars[stack_name]`, or `{}` when the stack declares none

These are defined only on that render task, as task-scoped variables. Rendered content stays in a registered result under `no_log`. A template that fails to render fails the run before anything is written, and the message names only the failed templates by stack-relative path.

### Deploy Exclusions

Stack-local documentation is repo-only. The discovery task drops every path matching `lxc_stack_sync_deploy_exclude_regex` before materialization:

- `<stack>/README` and `<stack>/README.*`
- `<stack>/docs/**`
