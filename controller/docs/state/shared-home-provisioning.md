# What the controller provisions in the shared home

The one shared ZFS home at `<zfs>/system/home` (D061) belongs to the deployment, not to any env: the
operator seeds the claude.ai credential, `~/.claude.json` and the tunnel login into it by hand, and
every env pod hostPath-mounts it at `/home/<user>`
([shared-home.md](../../../docs/platform/shared-home.md)). Two things in it are still the
controller's to create and own before a pod arrives — the home directory itself, and the mountpoint
each per-env home overlay lands on ([home-and-overlays.md](../kubernetes/home-and-overlays.md)).
Both run inside `_bring_up` and nowhere else, so the next bring-up of *any* env — a create, a start,
a reset, or the start half of a restart — repairs the shared home for every env at once.

## The home directory: created once, ownership reconciled every bring-up

`ensure_system_home` mkdirs the home and chowns it to the home uid on every bring-up rather than
once. The pod's hostPath mount is `DirectoryOrCreate`, so the kubelet can create the dir `root:root`
ahead of the controller, and a create-once chown would never repair that. An env that meets a
root-owned `0755` home cannot create files in it, since it runs as the home uid: its github-auth
setup step's `git config --global` fails `EACCES` and setup never completes.

The chown is **top-directory-only**. It must not recurse into the operator-seeded content the home
holds — the claude.ai credential, `~/.claude.json`, the tunnel login, the dotfiles — which a
recursive chown would re-own.

## An overlay's mountpoint is the controller's, not the kubelet's

A per-env persistent overlay is backed by `home/<dir>` in the env's own folder
([storage-and-metadata.md](storage-and-metadata.md)), but the pod mounts it at `$HOME/<dir>` — a
path *in the shared home*. So `ensure_env` creates that mountpoint too, in `<zfs>/system/home`,
before the pod is composed, chowning what it created to the home uid. Left to the kubelet, the
missing directory is materialised `root:root`, and being in the shared home it is durable and
fleet-wide: every env that does **not** declare that overlay then meets it as an unwritable
directory on its own `$HOME`.

Creation is **create-only**, the same posture the per-env overlay and sidecar dirs take: a name an
env declares may already hold operator content here, so an already-present directory keeps its
ownership and its contents.

## The stub sweep is what repairs a mountpoint that was already there

Ownership of a directory pre-create found in place is `ensure_system_home`'s to repair, and only
when it is **empty** — that is the kubelet-stub signature, since no env can write into a root-owned
stub, so a root-owned directory holding anything was not the kubelet's and must not be silently
re-owned. The reconcile therefore reaches exactly one level down: every top-level entry that is a
real directory, root-owned and empty is chowned to the home uid. It runs earlier in the same
bring-up than the manifest-driven `ensure_env`, so a stub bearing a name this env is about to
overlay is repaired first and pre-create then finds it present and correct.

Two kinds of entry are passed over rather than examined. A **symlink** is not a stub, and chowning
through one would re-own a target outside the shared home, so it is skipped rather than followed; a
top-level **file** is out of scope entirely. What that leaves untouched is the operator-seeded
content the top-directory-only posture exists to protect. The controller reads these directories
through its own `/zfs` mount and never sees a running env's overlay content, so a populated overlay
cannot read as an empty stub here.

## A mountpoint that cannot be created does not fail the bring-up

Creating a shared-home mountpoint is the one piece of storage provisioning that is logged rather
than raised. The shared home is seeded by hand and writable by every env pod, so a name a manifest
declares can already be taken by something `mkdir` refuses — a broken symlink slips past the
existence check and raises `FileExistsError`. That raise would reach `_bring_up`'s catch-all
([operations.md](../lifecycle/operations.md)) and fail **every** env's bring-up, not just the one
that declared the name. The env that declared it may still meet a stub; one bad name can never take
the fleet's bring-ups down.

The tolerance is scoped to the shared home: a `home/<dir>` or `sidecars/<sub>` that cannot be
created is a real provisioning failure and still raises. Those are the controller's own paths, where
nothing but a fault can take the name.

Neither the home's own chown nor the sweep's **reports** its outcome, unlike the `state/` and
`work/` chowns that file a stored warning naming the Start/Reset remedy
([storage-and-metadata.md](storage-and-metadata.md)). A chown that could not be applied here is
logged, and the next bring-up of any env is what tries again — which is also what lets the suites
run as a non-root user.
