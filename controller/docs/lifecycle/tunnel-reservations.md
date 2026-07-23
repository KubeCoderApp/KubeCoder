# Tunnel reservations — the ledger, the reaper, and reclaim

VS Code allows an account only a small number of tunnel reservations, and it exposes no "list my
reservations" API — so KubeCoder keeps its own books (slice 105). An env's tunnel identity
(`code_tunnel.json`) persists in its per-env `.vscode-cli-data` home overlay, and the set of those
persisted files across all envs **is the ledger**: the authoritative, orphan-tolerant list of the
reservations KubeCoder holds. The controller owns all reclaim timing (the worker no longer
unregisters on shutdown — B6 revises D123); everything below lives in `tunnel_reservations.py`,
hooked into the start/delete funnels by `EnvironmentService`.

## The ledger and the cap

- One reservation = one persisted file at `<env-dir>/home/.vscode-cli-data/code_tunnel.json`
  (`CODE_TUNNEL_RELPATH`). The env dirs are enumerated exactly as the recovery pass enumerates
  them: metadata-backed envs via `MetadataStore.list_env_ids()`, metadata-less remnants via
  `orphan_env_dirs()` — the two partition the env dirs by `metadata.json` presence, so nothing is
  counted twice.
- **Accounting counts orphans** (`_count_ledger`): a leaked file still pins a slot on the account,
  so skipping the metadata-less ones would over-count free slots.
- The cap is the `maxTunnels` config key (`ControllerConfig.max_tunnels`, default 10,
  optional-with-default like `timezone`). It bounds what **KubeCoder** allocates — the operator may
  use the account's remaining slots for other purposes — and is never a claim about the account's
  true total. The count-cap *shape* mirrors the admission gate's
  [`maxEnvironments`](admission.md); the two caps are independent.
- The reclaim **delay** (10 minutes, `RECLAIM_DELAY`) and the **tick** (`TICK`) are module
  constants, deliberately not config fields (operator ruling, design §10a) — the same posture as
  `recovery.GRACE`/`TICK`.

## The actuator: the reclaim sidecar

The controller cannot unregister a reservation itself — `code tunnel unregister` takes no target
and acts only on a local data dir's `code_tunnel.json`. The actuator is the
`kube-coder-tunnel-reclaim` sidecar in the controller pod: `ReclaimSidecarClient` POSTs a file's
raw bytes to `POST http://127.0.0.1:8092/unregister` (pod-loopback only, no auth — design §10c)
and the sidecar runs the CLI against the shared account login, answering `{"ok": bool}`.

**Every reclaim is confirmation-gated**, and `_reclaim` is the only place a ledger file is
deleted: the persisted `code_tunnel.json` is removed only after the sidecar confirms the
unregister. Any other outcome — transport error, timeout, non-200, `ok: false` — leaves the file
(and the slot) for a later pass, because a deleted file with a live reservation is an orphan the
account can never shed, while a kept file with a dead reservation costs one redundant unregister.

## The reaper (R2 + the orphan sweep)

`TunnelReservationLoop` is the standard periodic daemon (injected clock, daemon thread on
`Event.wait`, a directly-callable `_tick_once`, per-item fault isolation — the
[recovery](recovery.md) shape), wired in the app lifespan as a one-shot startup kick plus the
periodic loop. Each pass:

- **R2 — delayed delete:** every env with `op == stop` whose `op_set_at` is older than the delay
  is reclaimed. A stopped env *inside* the window keeps its reservation — that linger is what lets
  a quick restart reuse the same tunnel id with no client popup churn.
- **R3 — cancel for free:** there is no timer to cancel. `start` re-stamps `op`/`op_set_at`
  (`MetadataStore.set_op`), so a restarted env simply no longer matches the reaper's
  `op == stop && age >= delay` predicate.
- **The orphan sweep:** any `code_tunnel.json` inside a metadata-less env dir is reclaimed — no
  other path will ever free that slot. The sweep is the *backstop* for rare teardown remnants, not
  the primary drain: a killed/grace-0 env stamps `op = stop` (kill records the op before touching
  the pod) and is drained by R2, and a still-live env still has metadata and is never swept.

**Ordering against recovery.** The recovery pass's orphan-*folder* sweep removes a metadata-less
remnant once it is past the recovery grace — deleting the only copy of any tunnel identity inside
it. The lifespan therefore runs the tunnel reaper's startup kick **before** the recovery kick, and
the sweep itself carries no age gate, so a remnant's reservation is reclaimed before the folder
goes.

## R4 — recycle on start, and the §10b degrade

When an env **starts**, `EnvironmentService.start` calls
`TunnelReservationService.recycle_for_start` right after the `op = start` stamp (so the starting
env is never its own candidate):

1. If the env's own `code_tunnel.json` exists, it needs no slot — a restart reuses its persisted
   identity (design §4) — and nothing else happens.
2. If the ledger is below the cap, a free slot exists — done.
3. Otherwise the **shut-down env with the oldest `op_set_at`** that still holds a reservation is
   reclaimed immediately, freeing its slot for the newcomer. Only `op == stop` envs are
   candidates — a live env's reservation is never taken. (`op_set_at` is re-stamped under the env
   lock on every `set_op`, giving a durable per-env total order; a cross-env tie is an accepted
   coin-flip.)
4. If nothing is recyclable, the env **still starts normally** — degrade, never refuse (§10b,
   the D176 posture). `recycle_for_start` returns a `warning` `EnvIssue`, which the bring-up
   records **after** its own issue-list clear (rule 2 in
   [storage-and-metadata](../state/storage-and-metadata.md)) — appended at the entry point it
   would be erased before anyone saw it. As a warning it survives the on-success
   `clear_error_issues`, so a green env still shows it; `issues` is already on the wire, so no
   contract changes.

`create` and `reset` do not run the recycle hook — the hook is the start funnel's.

## Delete ordering (B5)

`_teardown_locked` reclaims the env's reservation **immediately before** `remove_env` wipes the
env folder: once the folder is gone there is no file left to ever unregister with. A delete-time
reclaim failure is the one miss no later pass can repair, so it is logged at ERROR ("the
reservation stays registered on the account until removed by hand") and the delete still
proceeds — a rare, accepted residual. `stop` and `kill` never reclaim inline (they only record
`op = stop` and delete the pod); their reservations are the reaper's, which is what R2's linger
window is for.
