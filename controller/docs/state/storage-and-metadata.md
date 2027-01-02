# The env's on-disk layout

The env's folder on the mounted ZFS share is the durable home for the state that cannot be derived
from live Kubernetes objects (D046). This doc is the **shape of that tree** — what the pool root
holds, what an env folder holds, and how the controller provisions and owns it. The `metadata.json`
record inside it is [metadata-record.md](metadata-record.md); the shared clones beside it are
[shared-repos.md](shared-repos.md). How these dirs reach a running pod is
[home-and-overlays.md](../kubernetes/home-and-overlays.md) and [mounts.md](../kubernetes/mounts.md);
the system-level home model is [shared-home](../../../docs/platform/shared-home.md).

## The pool layout is nested per project (D122)

The controller mounts the share at `storage.zfsMountPath` (e.g. `/zfs`) and owns the tree
(`storage.py`, `layout.py`). The pool root holds one **per-project `<slug>/` dir** for every project
that has an env, plus `system/`. Each project dir nests two siblings: env-**unique** `envs/<hash>/`
folders and env-**shared** `repos/<repo-slug>/` clones.

```
<zfs>/<slug>/envs/<hash>/metadata.json
<zfs>/<slug>/envs/<hash>/ssh_host_key      # with a `stepCa`: the env's SSH host key + certificate (0600 key)
<zfs>/<slug>/envs/<hash>/ssh_host_key-cert.pub
<zfs>/<slug>/envs/<hash>/work/...          # the repo checkouts (the manifest lives in the primary one)
<zfs>/<slug>/envs/<hash>/home/<dir>/...    # one dir per per-env persistent home overlay (D096)
<zfs>/<slug>/envs/<hash>/sidecars/<sub>/…  # each catalog service's persistent data (D096)
<zfs>/<slug>/envs/<hash>/state/...         # the worker daemon's private per-env state (D099)
<zfs>/<slug>/repos/<repo-slug>/...         # one shared clone per shared-repo URL (D122)
<zfs>/system/home                          # the one shared home, mounted on every env pod
<zfs>/system/ssh_host_key                  # without one: the SSH host key every env shows (0600)
<zfs>/system/ca/<suffix>.pem               # without an HTTPS proxy: KubeCoder's CA for that DNS suffix, `invalid.pem` for none (0600)
<zfs>/system/recents.json                  # the repo MRU
<zfs>/system/notification-cursors.json     # each named client's fleet-stream notification position
<zfs>/system/client-credentials.json       # the minted surface-① client credentials, hashed
<zfs>/system/timers.json                   # every project's timers and their run records
```

`<slug>, <hash>` is exactly `naming.split_env_id(env_id)`. **The env-id does not nest** — it stays
`<slug>-<6hex>`, the Kubernetes object / label / DNS name; only the *path* derived from it does. That
derivation lives once, in `layout.py`, and every path site consumes it — storage, metadata, the pod
hostPaths, the read model's `storage.envFolder` — so the dirs the controller provisions and the dirs
the pod mounts cannot drift.

The nesting is what puts a project resource out of reach of a per-env operation **by construction**: a
**reset** clears only the children of `envs/<hash>/`, and a **delete** removes only `envs/<hash>/` —
never the `<slug>/` parent, its `repos/`, or a sibling env — so a shared clone survives both without a
guard being written. A delete that empties the last env of a project leaves the empty `<slug>/` shell
in place. Everything deployment-wide lives under `<zfs>/system/` (D061).

The env folder's two `ssh_host_key*` files are the outlier in that tree: durable controller-owned
state that is neither a tier nor `metadata.json`, written by the SSH host-identity service rather than by
`ensure_env` and mounted by no pod
([ssh-host-identity.md](ssh-host-identity.md)).

## The env folder's tiers (D096)

Three children back a distinct durable tier, and one is not the controller's to read:

- **`work/`** — the checkouts. The controller clones into it as root, so every bring-up ends with a
  recursive `chown_env_work` to `storage.homeUid`, the uid the pod runs as. The env file routes
  write into it too, through the pod's view of `/work`, and give what they create that same owner
  ([env-files.md](../surfaces/env-files.md)).
- **`home/<dir>`** — one dir per **per-env persistent** home overlay: the system list unioned with
  the `homeOverlays` of the env's profile, the manifest and every selected toolchain (D115). The
  **shared** tier is the
  single `<zfs>/system/home`; the **per-pod** tier — an ImageVolume and an `emptyDir` — has no
  counterpart on the share at all, which is what keeps it out of every env's reach but its own.
- **`sidecars/<service>`** — one per catalog service, named by the service's catalog key, holding
  that service's persistent data.
- **`state/`** — the worker daemon's **private** dir (D099). The controller provisions, chowns and
  lifecycle-manages it and **writes nothing** inside it; the worker is its sole writer. It reads
  exactly one thing there, and only for an env whose worker cannot answer: the session registry
  `runtime-state.json`, for a stopped or unreachable env's session set
  ([status-derivation.md](status-derivation.md)).

A **restart** preserves `state/` so the worker can restore its sessions (D069). A **reset** is a
clean re-provision: `StorageManager.reset_env` clears **every** child of the env folder but
`metadata.json` — `work/`, `state/`, `home/` and `sidecars/` alike — and recreates nothing, so the
bring-up's `ensure_env` re-provisions exactly what the freshly-read manifest asks for and a
directory the manifest no longer declares does not come back. That sweep takes an env's own **SSH
host identity** with it, which is the intended reading of "clean re-provision": the env comes back
with a freshly minted key. The operator notices nothing, because the new key is certified under the
same host CA; where the deployment has none, the env shows the key under `system/`, which no reset
touches. It names no child of the folder, so a future tier is discarded without an edit there, and a
child that cannot be removed **raises** rather than being swallowed: the reset runs inside
`_bring_up`'s error-protected region, where the failure is recorded as a failed bring-up instead of
the env coming back up over content the operator asked to have discarded. A **delete** removes the
env folder through the same iteration, then takes `metadata.json` last so an interrupted removal
leaves either a resumable record or a metadata-less remnant for the orphan sweep (D131,
[stuck-env.md](../lifecycle/stuck-env.md)).

## `ensure_env` provisions; the chown policy differs by tier

`StorageManager.ensure_env(env_id, persistent_overlay_dirs, service_subfolders)` creates the tree
idempotently — `work/`, `state/`, one `home/<dir>` per persistent overlay, one `sidecars/<service>`
per service, plus each persistent overlay's **mountpoint** in the shared home
([shared-home-provisioning.md](shared-home-provisioning.md)) — and never touches an existing
checkout. Ownership is where the tiers part:

- An overlay or sidecar dir is chowned **only when this call created it**. An already-present dir
  keeps its ownership and contents, so a service that re-owned its data dir as its own uid survives a
  restart and a persistent overlay's contents persist.
- `state/` is **reconciled on every bring-up**, recursively, because the dir can appear root-owned
  behind the controller's back: its hostPath mount is `DirectoryOrCreate`, so the kubelet creates it
  as root when the pod wins the race, and after a reset removed it this same call recreates it as
  the root-running controller. A
  root-owned `state/` makes the worker's registry write fail `EACCES` and every session create 500,
  with neither Start nor Reset healing it — which is what a create-once chown cannot repair. Only the
  ownership is reconciled, so a restart still preserves the worker's sessions.
- The shared home is a tier of its own — reconciled for the same `DirectoryOrCreate` reason, but
  top-directory-only, plus one level down for the overlay mountpoints:
  [shared-home-provisioning.md](shared-home-provisioning.md).

A non-root controller (the tests) logs a failed chown instead of raising. The `state/` and `work/`
chowns also **report** their outcome: each returns whether it succeeded, and the bring-up files a stored
`warning` naming the Start/Reset remedy when one fails ([issues-channel.md](issues-channel.md)) — the
pod still comes up, so it is a warning, not an error.

## Enumerating envs under the nested layout

`metadata.json` sits two levels down, so `MetadataStore.list_env_ids()` walks both: each non-`system`
pool-root `<slug>/` dir that has an `envs/` child, then every `envs/<hash>/` holding a
`metadata.json`, yielding `<slug>-<hash>`. `system/`, a `<slug>/` carrying only `repos/`, and the
`repos/` sibling are all skipped, so a project resource is never mistaken for an env.

`orphan_env_dirs()` is the exact inverse at the env leaf — an `envs/<hash>/` with **no**
`metadata.json` — and likewise never yields a `<slug>/` parent or a `repos/` sibling. It is the
candidate set for the orphan sweep ([stuck-env.md](../lifecycle/stuck-env.md)), which reconstructs the
env-id through `layout.env_id_from_env_path`: the leaf name alone is just `<hash>`.

## The repo MRU

`<zfs>/system/recents.json` holds the repos the operator has created envs from, newest first, deduped
and capped at `RECENTS_LIMIT = 10`, pushed on each create. `MetadataStore` maintains it under its own
single lock rather than an env lock, because the file belongs to no env. An unreadable or malformed
file reads as an empty list — a suggestion list is not worth failing a request over — but an
**absent** file, which is just a share nobody has created on yet, is the only one that degrades
*silently*: a file that is there and yields no list logs at `error`, because the empty answer is
fleet-wide and the next `record_recent` writes it back over the file. It feeds
[repo-discovery.md](../config/repo-discovery.md).
