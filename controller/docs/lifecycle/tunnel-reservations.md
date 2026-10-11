# Tunnel reservations — the ledger, the reaper, and reclaim (D188)

A VS Code account may hold only a small number of tunnel reservations, and VS Code exposes no "list
my reservations" API — so KubeCoder keeps its own books, and the books are the **persisted identity
files themselves**. Each env's `code_tunnel.json` lives in its per-env `.vscode-cli-data` home
overlay on the ZFS share, which the controller reads directly; the set of those files across all
envs *is* the ledger of the reservations KubeCoder holds, and it is the only orphan-tolerant source
of truth available. The controller owns **all** reclaim timing. Everything below is
`tunnel_reservations.py`, hooked into the start and delete funnels by `EnvironmentService`.

## The ledger and the cap

One reservation = one file at `<zfs>/<slug>/envs/<hash>/home/.vscode-cli-data/code_tunnel.json`
(`CODE_TUNNEL_RELPATH`). The overlay directory is a per-env persistent home tier
([home-and-overlays.md](../kubernetes/home-and-overlays.md)); the filename is the VS Code CLI's, not
KubeCoder's, and its persistence across a stop/start is what lets a restarted env reuse the same
tunnel id.

Counting walks both halves of the share: metadata-backed envs via `MetadataStore.list_env_ids()`
and metadata-less remnants via `orphan_env_dirs()`. The two partition the env dirs by
`metadata.json` presence, so nothing is counted twice — and **orphans count**, because a leaked file
still pins a slot on the account, so skipping them would over-count free slots.

The cap is the `maxTunnels` config key (`ControllerConfig.max_tunnels`, default 10 —
[config-model.md](../config/config-model.md)). It bounds what **KubeCoder** allocates; the operator
may spend the account's remaining slots elsewhere, so it is never a claim about the account's true
total. The reclaim **delay** (`RECLAIM_DELAY`, 10 minutes) and the loop **tick** (`TICK`, 60 s) are
module constants rather than config keys, on the same reasoning as `stuck_env.GRACE`: the delay
shapes the user experience, so it is a considered, baked-in default.

## The actuator: the reclaim sidecar

The controller cannot unregister a reservation itself — `code tunnel unregister` takes no target and
acts only on a local data dir's `code_tunnel.json`. The actuator is the `tunnel-reclaim` sidecar
container in the controller pod
([tunnel-reclaim/docs/actuator.md](../../../tunnel-reclaim/docs/actuator.md)):
`ReclaimSidecarClient` POSTs a file's raw bytes to `http://127.0.0.1:8092/unregister` (pod loopback
only, no auth) and the sidecar runs the CLI against the shared account login, answering
`{"ok": bool}`. The client's 15 s timeout deliberately outlives
the sidecar's own cap on the CLI invocation, so a slow unregister is decided by the sidecar's
verdict rather than by the client giving up. Anything that is not a `200 {"ok": true}` — transport
error, non-200, `ok: false`, a garbled body — is "not confirmed".

**Every reclaim is confirmation-gated**, and `_reclaim` is the only place a ledger file is deleted:
the file is removed only *after* the sidecar confirms the unregister. Never the other way around — a
deleted file with a live reservation is an orphan the account can never shed, while a kept file with
a dead reservation costs one redundant unregister on a later pass.

## The reaper owns the timing

`TunnelReservationLoop` is the standard periodic daemon (injected clock, daemon thread on
`Event.wait`, a directly-callable tick, per-item fault isolation — the
[stuck-env](stuck-env.md) shape). Where its startup kick sits in the lifespan is
[startup-and-daemons.md](../architecture/startup-and-daemons.md). Each pass does two things:

- **the delayed delete** — every env with `op == stop` whose `op_set_at` is older than the delay is
  reclaimed. A stopped env *inside* the window keeps its reservation, and that linger is what lets a
  quick restart reuse the same tunnel id with no client popup churn. There is no timer to cancel on
  restart: `start` re-stamps `op`/`op_set_at`, so a restarted env simply stops matching
  `op == stop && age >= delay`.
- **the orphan sweep** — any `code_tunnel.json` inside a metadata-less env dir is reclaimed, with no
  age gate, because no other path will ever free that slot. It is the *backstop* for rare teardown
  remnants, not the primary drain: a killed or grace-0 env stamps `op = stop` and is the delayed
  delete's, and a live env still has its `metadata.json` and is never swept.

**The sweep must precede the stuck-env pass's orphan-folder sweep**, which removes a metadata-less
remnant outright and with it the only copy of the identity inside — [stuck-env.md](stuck-env.md).
That is why the sweep carries no age gate of its own, and why the lifespan orders the two startup kicks.

## Recycle on start, and the degrade

`EnvironmentService.start` calls `recycle_for_start` immediately after its `op = start` stamp, so
the starting env is never its own candidate (only `op == stop` envs are):

1. Where `controllerConfig.codeTunnel.enabled` is off the env is composed with no `codeTunnel`
   block, so it registers no tunnel and needs no slot: nothing is claimed, nothing is recycled and
   no degrade is recorded for a tunnel the env was never going to get.
2. If the env's own `code_tunnel.json` exists it already holds its slot — a restart reuses the
   persisted identity — and the cap needs no headroom for it.
3. If the ledger is below the cap, a free slot exists.
4. Otherwise the **shut-down env with the oldest `op_set_at`** that still holds a reservation is
   reclaimed for the newcomer. A running env's reservation is never taken. (`op_set_at` is
   re-stamped under the env lock on every `set_op`, giving a durable per-env total order; a
   cross-env tie is an accepted coin-flip.)
5. If nothing is recyclable the env **still starts normally** — degrade, never refuse. Only its code
   tunnel goes short.

The degrade returns a `warning` issue rather than raising, and the bring-up records it **after** its
own issue-list clear — appended at the entry point it would be erased before anyone saw it. As a
warning it survives the on-success error clear, so a green env still shows it
([issues-channel.md](../state/issues-channel.md)). `create` does not run the hook — it is the start
funnel's, and a **reset** runs it too: the wipe below takes the env's identity file with everything
else, so the pod a reset brings up registers a brand-new tunnel — where the deployment composes one
— and must clear the cap like any newcomer. Its recycle runs *after* the wipe, when the env no
longer holds a reservation of its own, so rule 2 above cannot exempt it.

## Reclaim before either folder wipe

Both paths that clear the env folder — a delete's `remove_env` and a reset's `reset_env` — reclaim
the env's reservation **immediately before** the wipe, through one shared
`EnvironmentService._reclaim_before_folder_wipe`: once the identity file is gone there is nothing
left to unregister with, and neither the reaper nor the orphan sweep can act on a file that is not
there. A failure there is therefore the one miss no later pass can repair — it is logged at ERROR
(the reservation stays registered on the account until removed by hand) and the operation proceeds
anyway, a rare accepted residual. `stop` and `kill` never reclaim inline; they only record
`op = stop` and delete the pod, leaving the reservation to the reaper's linger window.
