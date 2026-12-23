# Never destroy an LXC from Ansible

The lifecycle creates and updates LXCs. It never destroys one. The operator
destroys an LXC by hand in Proxmox, and the next run creates it again if its
inventory entry remains.

This decision supersedes
[ADR-0005](0005-use-persistent-policy-for-destructive-lifecycle-plans.md),
which let an inventory setting authorize removal and release-based rebuilds.

Destroying an LXC is rare and cannot be undone without a backup. The rebuild
path compared only Debian releases, so it could not tell whether the root disk
held data worth keeping. With both settings on, a template change could also
have let the nightly deploy wipe LXCs unattended.

- An inventory entry with `state: absent` fails planning, so the run changes
  nothing.
- A run no longer reads each guest's Debian release. Changing `ostemplate` has
  no effect on an existing LXC.
- The [manual procedure](../inventory-structure-guide.md#replacing-or-removing-an-lxc)
  covers a release upgrade, one LXC at a time.

If a fleet-wide upgrade makes the manual steps tedious, script them then, from
what that upgrade needed.
