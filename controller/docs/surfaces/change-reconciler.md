# The change chokepoint

How `change_reconciler.py` turns a change to an environment into the state its subscribers see.
`ChangeReconciler` is the one place that answers "did this env change?" — it re-derives the env's
projection and hands it to both surface-① state streams, the per-env [`EnvStateHub`](env-state-stream.md) and the fleet-wide
[`FleetStreamHub`](fleet-stream.md). It derives a **second** value beside the projection and hands it
to the fleet hub alone: the env's Claude Code session set, which rides its own channel rather than the
projection (D233, [fleet-stream.md](fleet-stream.md#the-session-channel-d233)) precisely so a Claude
turn moves no env card. The statuses it publishes are derived in
[status-derivation.md](../state/status-derivation.md); the worker-push channel that drives a
re-render mid-run is [notifications.md](notifications.md).

## The reconciler is the single change chokepoint

`reconcile(env_id)` is called by seven producers — the watch's composed change hook, the lifecycle
service, the [stuck-env pass](../lifecycle/stuck-env.md), the
[upgrade roll](../lifecycle/upgrade-roll.md), the [notification manager](notifications.md), the
rename service and the repo-cleanup service — after any of them changes an env or learns that it
changed. It re-reads the projected `Environment` and hands it over, save the one change it holds
back ([below](#an-in-use-envs-instant-is-not-a-change)). **Publish only through the
reconciler**: a service that pushes for itself escapes the comparison below and double-renders or
renders nothing. Neither hub observes the cluster, so "did it change?" has exactly one answer per
process.

`baseline()` walks every env and publishes each projection and each session set the same way
(post-restart, post-resync). That is the pass that hands a per-env subscriber attached before the
watch's first sync its connect snapshot, and that seeds all three change gates — so the first
post-startup reconcile of an env that has not moved pushes nothing to a client attached since.

## What is published is state, and nothing else (D225)

No display word, no event type, no severity, no judgement about whether a human should be told. That
decision is the client's, taken against the state it holds
([topology.md](../../../docs/architecture/topology.md)). Nothing in this module reads the env's
desired-op marker or keeps a per-env memory of anything a card once said.

## One comparison, over the whole `Environment` (D166)

The change gate is a **single value comparison over the whole projection**, held by each hub, not a
per-field trigger enumeration here. The fleet hub's session gate is a second, independent comparison
of the same shape over a value that is not part of the projection at all; the two never gate each
other. Each field used to earn its own copy-pasted trigger block, so a
projected field with no block of its own was silently undeliverable: D092 added `setup`, then
`status_reason`; D126 widened the worker's *sending* side to the whole `/status` document while
nothing widened the receive side, leaving the tunnel-active transition to freshen the controller's
cache and push nothing. Comparing the whole projection completes that on the receive side and keeps
it complete: the next projected field joins the comparison instead of needing a block someone forgets
to write. It also overrules D165's rule that the issues channel adds no trigger of its own — `issues`
and `cleanupPending` move a frame like any other projected field.

The gate therefore compares assembled **prose**, and stays quiet across repeat reconciles only
because an unchanged env re-derives an identical list: entries carry no per-read-varying value and
their ordering is fixed. An entry that ever embedded a count, an age or a timestamp would turn the
gate into a spammer — a constraint the issues channel owns and keeps
([../state/issues-channel.md](../state/issues-channel.md)).

The **absence** of worker detail is itself a compared value — a stopped or unreachable env has no
worker-status cache entry, so it projects no setup, session, tunnel or sshd detail (`None`) and no
running setup (`false`). Absence is a state, not a missing observation. The session **set** is the one
value that does not degrade to absence with the cache entry: `EnvironmentStore.sessions` falls back to
the worker's own session registry on the share, so a stopped env publishes the interactive sessions
its next boot restores (D234, [../state/status-derivation.md](../state/status-derivation.md)).

### An in-use env's instant is not a change

One projected field cannot be compared by value: an env in use projects `lastEnvActivity` as the
instant of assembly (D287, [env-activity.md](../../../docs/architecture/env-activity.md)), so two
projections of an unchanged in-use env always differ in it, and the hubs' gate would push a frame on
every reconcile. So the reconciler remembers the projection it last handed over for each env, with
its in-use bit (`EnvironmentStore.project`'s `Projection`), and holds back one that is in use at both
ends and differs from it in that instant alone — on `reconcile` and `baseline` alike. A frame
therefore moves when the env goes in or out of use, when its recorded value moves or when another
field does, and never because time passed; an in-use frame carries the instant it was handed over
and ages in the client's hands. The memory goes with the env on `forget` and on the vanish arm.
`publish_repaired` hands over without the lock or the memory, which costs at most one extra frame
for an in-use env.

## Derive and publish are one unit (D130)

Both happen under the reconciler's **single** lock, deliberately including the derive. With the
derive outside it, two threads reconciling the same env interleave in exactly the wrong order: the
one holding the *older* snapshot publishes after the newer one, so both hubs' change gates come to
rest on the stale projection and the controller then stays quiet about a card it has just made wrong.
Holding the lock across the publishes costs nothing, because neither hub's publish blocks — each
writes one coalescing slot per subscriber and wakes it.

The lock is one **global** lock, not sharded per env: the env count is capped low in this homelab
deployment, so its contention is immaterial and the simpler model avoids new lock-ordering surface.

The unit is atomic against the other holders of that lock, **not** against the watch thread, which
writes the live cache without it — so a projection can still straddle a cache update. That skew is
bounded and self-correcting: the pod update that caused it fires its own `on_change`, and the next
reconcile publishes the corrected projection.

### Lock ordering — the invariant this rests on

The reconciler's lock sits **above** whatever `EnvironmentStore.get` takes: the live cache's lock,
and — on the [poison-record repair](../state/metadata-repair.md) branch — the per-env
`MetadataStore` lock. The vanish arm's `has_record` confirmation below takes **no** lock — it is a
bare `stat` — so it adds no edge to this ordering. So the reconciler holds its lock across a metadata *write*. That repair is the
one exempt write, and `metadata.py` keeps its reads lock-free precisely to keep the edge that narrow.

What makes it acyclic is that the edge runs **one way**: no caller may hold a metadata env lock
across a call into this class that takes the lock — `reconcile`, `baseline` and `forget` alike, since
the cycle closes through any of them. Every holder of `MetadataStore.locked` outside the store leaves
its `with` block before reconciling. The one call a lock holder does make into this class is the
quarantine's `publish_repaired`, which takes no lock here.

## Departure, and the two publishes that run outside the transition machinery

**D238 — a record still on the share is never announced as departed.** There are two vanish paths,
and the reconcile one confirms before it announces.
`EnvironmentStore.get` answers `None` both for a record that is absent and for one whose read
faulted — deliberately one answer ([metadata-repair.md](../state/metadata-repair.md)) — and this arm
is the single consumer that turns that `None` into something a user sees. So it asks
`EnvironmentStore.has_record(env_id)` first: a bare, lock-free `stat` of the record path in which
only a plain not-found is absence, because **a path it cannot stat is present** — answering absent on
a filesystem fault is exactly the false departure being ruled out. A record still on the share ⇒
neither hub forgets, nothing publishes, and the arm logs at `error` that the env is being kept on
both streams rather than announced as departed. A record genuinely gone still rides *this* reconcile
to both hubs: the confirmation adds no delay, no absence counter and no retry.

It covers every way `get` can answer `None` over a record that is on disk, not the read fault alone —
a poison record whose repair write itself failed is held on both streams the same way, rather than
announced as departed.

The discrimination is made by each consumer that turns the `None` into something a user sees, never
by `MetadataStore.read` itself: a producer-side *unreadable* outcome plumbed through its two dozen
callers, and hardening `forget` with an absence counter, were both weighed and refused, and every
caller of `read` still gets the single answer and nothing beside it. Three other consumers ask
`has_record` for the same reason — `EnvironmentStore.list`, whose `unprojectable` class keeps a
diffing client from reading a read fault as a deletion, and the env resource's two `read` routes,
`GET /environments/{envId}` and its `/state` stream, which answer `503 environment-unreadable`
rather than `404` for a record that is still there
([reconcile-from-cluster.md](../state/reconcile-from-cluster.md#a-read-fault-is-a-degradation-not-a-departure)).

`forget(env_id)` is the delete path's own vanish — the env folder is gone, so nothing can re-derive
it. It runs under the lock, so a concurrent reconcile holding a pre-delete projection cannot publish
it back behind the departure. It carries the env-id alone: a client of either stream already holds
the env's last-known state, so nothing about the departed env has to ride with it.

Two more publishes are reached from outside the transition machinery, and each has to push for
itself — plus one call that is deliberately not a publish at all:

- **`publish_repaired(env_id)`** — the [poison-record repair](../state/metadata-repair.md), wired at
  the composition roots. The reads that most often meet a corrupt record are the lifecycle services'
  own, which reconcile nothing afterwards, so the repaired env would otherwise sit stale on both
  streams until something unrelated moved it. It publishes the projection to **both** hubs — and no
  session set, because a repair moves none and the startup baseline covers that env anyway — and holds
  **no** lock —
  load-bearing rather than merely unnecessary, since the repair can fire from a read this reconciler
  itself takes while holding a plain, non-reentrant lock.
- **`publish_agent_notification(env_id, message)`** — a worker notification forwarded verbatim onto
  the fleet stream's [notification channel](fleet-stream.md), the one fact no later fetch recovers. A
  notification is not a state change, so it holds no lock and moves neither stream's state channel.
- **`job_settled(env_id)`** — the [lifecycle gate's](../lifecycle/gate.md) `on_settled`, fired as an
  env's last outstanding job finishes. It carries **no projection**: it pokes the env-state hub
  awake, moves neither change gate and takes none of this class's lock, because it answers "that job
  is over", not "did this env change?". Its one consumer is a held ① `wait`, which re-reads the gate
  on it; a stream subscriber woken by it takes an empty slot and writes nothing
  ([env-state-stream.md](env-state-stream.md)). Without it, a bring-up that published its satisfying
  projection *while it still held the job slot* — a kept pod that was already Ready, so nothing
  changed after — would leave that wait sitting until its budget expired.

## The projection is the payload

What rides a state frame is the **full `Environment`** the store projects, so anything the projection
assembles — the issues channel, `cleanupPending`, worker-derived detail — reaches a client with no
frame-side assembly step and no second definition to keep in sync.
