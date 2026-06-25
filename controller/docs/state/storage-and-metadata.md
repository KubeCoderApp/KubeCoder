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
<zfs>/<env-id>/<service-subfolder>/...   # per-service persistent data
<zfs>/system/home                 # the one shared home, mounted on every env pod
<zfs>/system/recents.json         # the repo MRU
```

Everything system-wide lives under `<zfs>/system/` so the pool root holds only env folders (D061).
`StorageManager` creates the env tree (`ensure_env`, idempotent, never touching an existing checkout),
chowns the work tree to the home uid after the root-running controller clones into it
(`chown_env_work` — see [provisioning.md](../lifecycle/provisioning.md)), wipes only `work/` on a
reset (`reset_work`), and `rm -rf`s the whole env folder on delete (`remove_env`) — the shared home is
never touched.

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
