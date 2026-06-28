# Storage layout & metadata

The env's folder on the mounted ZFS share is the durable home for the small amount of state that
can't be derived from live Kubernetes objects (D046). The shared-home storage model is
system-level ([shared-home](../../../docs/platform/shared-home.md)); this doc is the controller's
on-share layout and the `metadata.json` record.

## The pool layout

The controller mounts the share at `storage.zfsMountPath` (e.g. `/zfs`) and owns the tree
(`storage.py`, `config.py`):

```
<zfs>/<env-id>/metadata.json
<zfs>/<env-id>/work/...            # the repo checkouts (the manifest lives in the primary repo)
<zfs>/<env-id>/home/<dir>/...      # one dir per per-env persistent home overlay (D096)
<zfs>/<env-id>/sidecars/<subfolder>/...   # each catalog service's persistent data (D096)
<zfs>/<env-id>/state/...           # the worker daemon's private per-env state (D099)
<zfs>/system/home                 # the one shared home, mounted on every env pod
<zfs>/system/recents.json         # the repo MRU
```

`<env-id>/state/` is the worker daemon's **private** per-env state (D099): the controller provisions,
chowns, and lifecycle-manages it and hostPath-mounts it into the dev container at
`/var/lib/kubecoder-worker`, but **never reads or writes its contents** — the worker is the sole
reader/writer (its session registry `runtime-state.json` lives there). Everything system-wide lives
under `<zfs>/system/` so the pool root holds only env folders (D061).

The env folder carries the durable counterparts of the three home tiers
([shared-home](../../../docs/platform/shared-home.md)): the **per-env persistent** overlays back
`home/<dir>` (one hostPath dir per overlay — the system list `.cache .npm .vscode-cli-servers
.vscode-server .vscode-remote-containers` unioned with the manifest's `homeOverlays`), and each catalog
service's data lives under `sidecars/<subfolder>`. The **shared** tier is the one `<zfs>/system/home`,
and the **per-pod ephemeral** tier (`.npm-global`, `.vscode-cli-data`) is an `emptyDir` with no on-share
backing.

`StorageManager.ensure_env(env_id, persistent_overlay_dirs, service_subfolders)` creates the env tree
(idempotent, never touching an existing checkout): `work/`, one `home/<dir>` per persistent overlay,
one `sidecars/<subfolder>` per service, and `state/` (the worker-private dir, chowned to the home uid
once at create so it survives a restart, D099). It **chowns only a freshly-created** overlay/sidecar
dir to the home uid (an already-present dir — and its content/ownership — is left untouched, so a
service that re-owned its data dir survives a restart and a persistent overlay's contents persist,
CT-07). It also chowns the work tree to the home uid after the root-running controller clones into it
(`chown_env_work` — see [provisioning.md](../lifecycle/provisioning.md)). On a **reset** it wipes
`work/` **and** `state/` (`reset_work` + `reset_state` — a fresh start has no sessions to restore;
`metadata.json`, `home/`, and `sidecars/` all survive, D090/D096); a **restart** (stop→start)
preserves `state/` so the worker can restore its sessions (D069); and a **delete** `rm -rf`s the whole
env folder (`remove_env`) — the shared home is never touched.

## metadata.json

`EnvMetadata` (`metadata.py`) is the durable per-env record: `envId`, `repo`, `createdAt`, the desired
`op`, `opSetAt`, and a recorded `lastError`. The env's *shape* is **not** stored here — it is read from
the on-disk manifest every reconstitution (D045). Two fields are load-bearing beyond identity:

- **`opSetAt`** — when the current `op` was last recorded. Stamped on create and refreshed on every
  `set_op`, so a legitimate `/start` resets the grace window the recovery pass measures against (see
  [recovery.md](../lifecycle/recovery.md)). `createdAt` is set once and is the wrong anchor for a
  long-lived env that is later started.
- **`lastError`** — set when an async bring-up/teardown fails (there is no pod to read a Failed phase
  from), so status derives `error` and the env is retained; cleared on a retry.

Writes are **atomic** (tmp file + rename) so a concurrent read never sees a partial file. The repo
**recents MRU** (`<zfs>/system/recents.json`) is maintained here too — deduped, capped at 10, pushed
on each create — feeding [repo-discovery.md](../config/repo-discovery.md).
