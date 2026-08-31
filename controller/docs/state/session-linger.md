# The last known session list (`sessions`)

`EnvMetadata.sessions` is the env's Claude Code session set as its worker last reported it, persisted
on the env's own `metadata.json`. It is what makes a **stopped** environment still report the sessions
it had. `session_linger.py` decides when a freshly pulled set is worth a write; the read side is
`EnvironmentStore.sessions`.

## Why it is durable at all (D234)

An env's session set reaches the controller only while its worker answers: the worker-status cache
entry is evicted on every exit from running-and-reachable, and with it every worker-derived detail
([status-derivation.md](status-derivation.md)). That is the right answer for the rest of that detail
and the wrong one for the session set.

**D234 — the last known session list lingers.** Nothing clears it while the environment is down: not
a stop, not `set_op`. Starting the environment is what moves it — the worker answers again, and the
live set replaces what was persisted. It is therefore the one documented exception to presence-gated
worker detail (D092/D099) —
the projection still carries none of it, but the fleet stream's
[session channel](../surfaces/fleet-stream.md#the-session-channel-d233) reports the persisted set
where the live one cannot be had. A **running** env whose worker went unreachable is the same case: its cache entry is
evicted too, so its frame carries the last known set rather than emptying.

That makes it a field on the durable record by this record's own criterion — state that cannot be
derived from live Kubernetes objects (D046) — because once the worker is gone there is nothing left to
derive a session list from. It joins `podAliveAt`, `restartsAtLastReady` and `issues`
([metadata-record.md](metadata-record.md)), and it is the second field there to persist a **contracts**
model, after `issues`. A record written before the field existed loads with an empty list, which reads
exactly as an env whose sessions were never observed.

The [quarantine reseed](metadata-repair.md) drops the list with every other field, by that repair's own
design: the reseed refuses to invent what it cannot read.

## When a set is written

`SessionLingerService.record(env_id, sessions)` takes each freshly pulled set and compares it against
what the record holds, on **membership**: `(name, state, mode, cwd)` per row — the row's identity minus
the two fields a Claude turn moves.

- **A membership change is written now.** A session created, ended or reaped is what the lingering
  list is *for*, so it must not wait on a tick. `state` is part of membership deliberately: an
  interactive session that ends leaves a `stopped` row behind before it is reaped, and that is a
  change by any reader's reckoning.
- **A move within the set is parked and flushed at most every five minutes.** `title` and
  `lastActivityAt` move on every Claude turn, and the cost that rules out a per-turn write is the
  **lock**, not the bytes: every write here is a whole-record read-modify-write under the env's own
  metadata lock — the same lock `set_op` takes — so a per-turn write would contend with start / stop /
  rename on every turn to persist data whose only reader is a stopped environment's row.
  `SessionLingerLoop` (`TICK = 300.0`) is the crash backstop over that.
- **An unchanged set parks nothing**, or every idle env would take a write every five minutes forever.

`MetadataStore.set_sessions` is the only writer of the field, and this service is its only caller: the
store stores what it is handed and decides nothing.

**One mutex covers the dirty map and the writes it decides.** That makes `record` and `run_pass`
totally ordered against each other, so a flush can never land a stale set behind a fresh membership
write. It sits **above** the metadata env lock and nothing takes it the other way — the service is
reached from the notification subscriber and from its own loop, neither of which is reachable from
inside the store.

## What drives it

`NotificationSubscriptionManager._refresh` — the one place a fresh `/status` lands
([notifications.md](../surfaces/notifications.md)) — hands the pulled set here on its own
`anyio.to_thread` hop, **after** the reconcile. The order is the point twice over: the stream frame
goes out before the disk write, and the write never runs under the reconciler's lock, which would
close an ordering edge [metadata-record.md](metadata-record.md) keeps open on purpose.

## The read side prefers the live set

`EnvironmentStore.sessions(env_id)` returns the worker-status cache entry's `sessions` when there is an
entry, and falls back to `EnvMetadata.sessions` when there is not — `[]` only when there is no record
either. **Cache-entry presence is what makes the live set win**: while the worker answers, the
persisted copy is never read, so a lingering list can never shadow a live one. An env whose sessions
were never observed still publishes `[]`, which is what a client draws "this env has none" from.
