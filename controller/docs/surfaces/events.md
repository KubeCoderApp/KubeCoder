# Controller events (surface ②)

How `events.py` turns an environment's changing state into the events the controller pushes to the
bot's callback sinks. The statuses it compares are derived in
[status-derivation.md](../state/status-derivation.md); the worker-push channel that drives a
re-render mid-run is [notifications.md](notifications.md).

Two collaborators split the job: `EventReconciler` decides *what* to emit, `EventEmitter` delivers
it.

## The reconciler is the single emit chokepoint

`reconcile(env_id)` is called by seven producers — the watch's composed change hook, the lifecycle
service, the [stuck-env pass](../lifecycle/stuck-env.md), the
[upgrade roll](../lifecycle/upgrade-roll.md), the [notification manager](notifications.md), the
rename service and the repo-cleanup service ([env-state-stream.md](env-state-stream.md)) — after
any of them changes an env or learns that it changed. It re-reads the projected `Environment` and the
controller's own `LivePod`, compares them against what it remembers for that env, and emits on a
difference. Emit **only** through the reconciler — a service that builds its own envelope escapes
every comparison below and double-announces or announces nothing. Nothing else in the controller
remembers an env's *previous* value of anything, so "did it change?" has exactly one answer per
process.

That is also why surface ①'s [pushed environment state](env-state-stream.md) is fed from here rather
than from an observer of its own: the hub is handed every projection this method derives, plus the
ones `baseline()` derives without emitting, and applies its own gate to them. Its publish is
non-blocking by contract, since it runs under the lock below.

## Derive, compare and enqueue are one unit (D130)

All three happen under the reconciler's **single** lock, deliberately including the derive. With the
derive outside it, two threads reconciling the same env interleave in exactly the wrong order: the
one holding the *older* snapshot enqueues after the newer one — `provisioning` landing on the card
after `ready` — and writes that older status/restart/detail state into the remembered maps, so the
controller then stays quiet about a card it has just made wrong. Holding the lock across the emits
costs nothing, because an emit is a non-blocking append onto a bounded queue that the delivery
thread drains — an overflow sheds an old envelope rather than making the producer wait — so a slow
or failing sink can never hold the lock (the emitter, below).

The lock is one **global** lock, not sharded per env: the env count is capped low in this homelab
deployment, so its contention is immaterial and the simpler model avoids new lock-ordering surface.

The unit is atomic against the other holders of that lock, **not** against the watch thread, which
writes the live cache without it — so the projected env and the `LivePod` read beside it can still
straddle a cache update. That skew is bounded and self-correcting: the pod update that caused it
fires its own `on_change`, and the next reconcile's detail gate emits the corrected projection.

### Lock ordering — the invariant this rests on

The reconciler's lock sits **above** whatever `EnvironmentStore.get` takes: the live cache's lock,
and — on the [poison-record repair](../state/metadata-repair.md) branch — the per-env
`MetadataStore` lock. So the reconciler holds its lock across a metadata *write*. That repair is the
one exempt write, and `metadata.py` keeps its reads lock-free precisely to keep the edge that narrow.

What makes it acyclic is that the edge runs **one way**: no caller may hold a metadata env lock
across a call into this class that takes the lock — `reconcile`, `baseline` and `emit_deleted`
alike, since the cycle closes through any of them. Every holder of `MetadataStore.locked` outside
the store leaves its `with` block before reconciling. The one call a lock holder does make into this
class is the quarantine's `emit_error`, which takes no lock here and reconciles nothing.

## The three triggers

Each trigger holds its own per-env memory and advances it **only when the trigger resolves** — on an
emit, or on the within-pass suppression below. Advancing on observation instead would let a change
first seen in a state that cannot emit be swallowed silently.

- **Status transition** (`_last`) — the derived status differs from the last emitted one → the event
  that matches the new status: `ready`/`started`/`stopped`/`error`, plus the transients
  `provisioning`/`starting`/`stopping`/`deleting`. A resume reaching ready is `started`, a first
  build reaching ready is `ready` — told apart by the env's recorded op, not by the status.
- **Involuntary restart** (`_last_restart`) — a `running` env whose pod restart fingerprint
  (`restart_count`, restart reason, exit code) advanced → a `restarted` event, even though the
  status stayed `running`. The fingerprint is taken from `EnvironmentStore.live_pod`, **not** from
  the projected `Environment`: the projection is derived from exactly that pod, so a trigger that
  must *decide* reads its inputs at the source rather than round-tripping through a shape it would
  then have to re-derive. The reason and the exit code ride the envelope's own `Environment` as pod
  facts (`pod.restartReason`, `pod.restartExitCode`) — this event **is** how a restart is reported,
  so nothing about it is filed on the [issues channel](../state/issues-channel.md). The gate is
  `running` **and** a live pod carrying a restart reason; because the fingerprint advances only on an
  emit, an advanced fingerprint first seen while the env is not running stays pending, and the later
  running reconcile fires it exactly once.
- **Detail re-render** (`_last_detail`) — one value-comparison over a per-env tuple of the projected
  env-detail fields: `setup`, `setupRunning`, `status_reason`, `mode`, the tunnel state and url, the
  session state, the sshd url, `issues` and `cleanupPending` (D166, below) → one
  `environment.updated` carrying
  the full refreshed detail. This is what keeps the card moving where the status is pinned — an advancing
  setup line on a `running`→`running` env (D097), the curated bring-up phrase (`Downloading
  <image>` → `Starting pod`) during a long image pull, the tunnel coming up, the SSH transport
  becoming reachable, a session opening or
  dying, an issue appearing, an env entering or leaving
  [recovery mode](../lifecycle/recovery-mode.md).

The **absence** of worker detail is itself a tracked value — a stopped or unreachable env has no
worker-status cache entry, so it projects no setup, session, tunnel or sshd detail (`None`) and no
running setup (`false`). Absence is a state, not a missing observation.

## One comparison over the projected env-detail fields (D166)

The detail trigger is a **single comparison**, not a per-field trigger enumeration. Each field used
to earn its own copy-pasted trigger block (D092 added `setup`, then `status_reason`), so a projected
field with no block of its own was silently undeliverable: D126 widened the worker's *sending* side
to the whole `/status` document while nothing widened the receive side, leaving the tunnel-active
transition to freshen the controller's cache and emit nothing — the card kept offering "Start
tunnel" until a manual re-render (#233). The collapsed gate widens D092 and completes D126 on the
receive side: **every** projected env-detail field is in the tuple, so the next projected field
joins a comparison instead of needing a block someone forgets to write.

Name the set accurately — never "the worker-status projection". Six members are
worker-status-derived (`setup`, `setupRunning`, tunnel state, tunnel url, session state, sshd url);
`status_reason`, `mode`, `issues` and `cleanupPending` are pod/metadata-derived. `mode` earns its
place in its own right rather than riding the entry it derives: consumers render it as a card fact
and key their banner off that field, so a card whose mode moved is a card to re-render.
`setupRunning` earns its own for the same kind of reason rather than riding the `setup` blob beside
it: it moves the moment a worker-status cache entry arrives, a pass on which the blob can still be
absent.

**The sshd member is its `url`, not its `state`** — the one place this tuple takes half a
capability. The url is present exactly while the transport is up, which is the only sshd fact a card
renders, while the state alternates `failed`/`starting` for as long as a crashing sshd's supervisor
keeps restarting it: tracking it would re-render every card on every backoff step. Any consumer
control gated on something else — a state, a certificate fact — therefore would not move live.

Tracking `issues` and `cleanupPending` **overrules D165's rule that the issues channel adds no
trigger of its own** ([below](#the-envelope-carries-the-whole-projection)). It also means the gate
compares assembled **prose**, which stays quiet across repeat reconciles only because an unchanged
env re-derives an identical list: live entries carry no `time` and the ordering is fixed (CT-34).
That dependency is pinned both ways — a test that a repeat reconcile of an unchanged env with a
non-empty `issues` stays quiet, and the comment at the tracked-tuple site — because an entry that
ever embedded a count, an age or any per-read-varying value would turn the gate into a spammer. The
SSH-transport entries read like such values and are not: their grace window
([../state/issues-channel.md](../state/issues-channel.md)) decides *whether* an entry derives and
never appears in its prose. The
setup-failure entry reads like such a value and is not one: the commands it names move only when a
step's outcome does, and `setup` is tracked beside `issues`, so the blob's own change is what fires
that event anyway.

## The detail re-render has a type of its own: `environment.updated`

The detail envelope is typed `environment.updated` — "no lifecycle moment happened, here is a fresh
snapshot" — never the lifecycle type the env's status and recorded op would derive. The recorded op
is a latch nothing clears, so a running env that was ever resumed re-derives `started` for its whole
running life; once the detail gate fires across that whole life rather than only during bring-up, a
lifecycle-typed re-render would make `environment.started` mean two things: it would re-fire the
bot's fresh, **untracked** issues broadcast on every tracked-field change of a `cleanupPending` env,
and re-head the tracked card with the last lifecycle word — a "Restarted" card silently reverting to
"Resumed", an `op=create` env's to "Ready" — a word that is no longer true. It would also silently
falsify every passage elsewhere that describes what `environment.started` fires on, such as the bot
doc's issues-notification trigger — "one notification per start without double-firing"
([event-rendering.md](../../../bot/docs/runtime/event-rendering.md)). The distinct type is also what
keeps the tuple safe to extend to a further projected field without re-auditing every consumer.

The bot needs **no** behavioural change for the type: an unmapped event type falls back to the
env's own status word for the card header, renders silently, and skips the issues broadcast. What
each type does to the header word — including the lifecycle words' transience — is the wire
catalog's and the bot doc's to state, not this one's.

## The detail envelope is suppressed when any other envelope fired on the pass

The detail envelope is emitted **only when no other envelope was emitted for that env on the same
pass** — neither a status transition nor an involuntary restart. Every envelope carries the same
full `Environment`, so a second one delivers nothing new — and, carrying a different type, it would
overwrite the typed event's header word with the plain status word. The restart term covers the pass
where some **other** tracked field moved alongside the restart — the tunnel coming back up as the pod
does. Without it that pass would fire an `updated` behind the `restarted` and drop the card's
"Restarted" word on the same pass that earned it. The remembered tuple is advanced regardless of the
suppression, so the next reconcile stays quiet rather than firing the swallowed re-render late.

The three envelopes are enqueued in the order restart → transition → detail, inside the same lock
the comparisons ran under.

## Baselining, first sight, and disappearance

`baseline()` records the current status, restart fingerprint and detail tuple for every env
**without** emitting, so a controller restart or a watch resync does not re-announce every running
env. The fingerprint and the detail tuple meeting an env they have never seen seed the same way —
the first cluster observation is that env's baseline — while the status transition is what
announces a brand-new env in the first place. When `reconcile` finds the env gone, all three
memories are dropped.

## Three envelopes are emitted directly, outside the trigger machinery

`environment.deleted` cannot be re-derived — the env folder and its `metadata.json` are gone by the
time it fires — so the display name is captured at delete-request time and threaded through
teardown. `agent.notification` re-emits a worker notification verbatim
([notifications.md](notifications.md)); it is not a status transition, so it holds no lock and
touches no remembered state, and the env still exists, so its name is read from the durable record.

`emit_error` is the third, and the narrowest: it projects the env and emits `environment.error` for
the [poison-record repair](../state/metadata-repair.md), the one producer that has to announce for
itself. The repair is most often met by `baseline()`, which is emit-free and seeds the remembered
state, so the transition that would otherwise carry the fault never fires. It deliberately holds
**no** lock, which here is load-bearing rather than merely unnecessary: the repair can fire from a
record read this reconciler itself takes while holding a plain, non-reentrant lock.

## The envelope carries the whole projection

Every envelope's `data` is the **full `Environment`** the store projects, so anything the projection
assembles — the issues channel, `cleanupPending`, worker-derived detail — rides into surface ② with
no event-side assembly step and no second definition to keep in sync. D165 drew a further
consequence here — that the issues channel adds **no trigger of its own**, a change confined to
live dead-weight detection reaching a consumer only on the next event — and D166 overrules it: the
channel and `cleanupPending` are tracked like any other projected field. That reasoning had stopped
holding even on its own terms once the broken-manifest and stale-worker warnings joined the
channel, feeding it off live state that moves no other trigger.

## The emitter — at-least-once, unordered fan-out

`EventEmitter` queues each envelope and a daemon thread `POST`s it to every callback URL with
`Authorization: Bearer <callback-secret>`, so a slow or failing sink never blocks the watch or the
request path. Each URL gets a ladder of its own, walked in turn.

### Delivery is retried until it lands; depth and age are what bound it (D221)

There is **no attempt limit**. A transport failure, a timeout, a `3xx` (redirects are not followed),
a `408`/`429` or any `5xx` keeps the ladder going, so a sink absent for minutes still receives what
was emitted while it was gone. An attempt count is the budget that case defeats: a node drain can
evict the bot alongside the controller and leave its replacement unschedulable until the node is
uncordoned — an absence measured in hours, which no attempt count over a sane backoff outlasts.

Two bounds terminate delivery instead:

- **Queue depth.** The pending queue holds `MAX_QUEUED_EVENTS = 200` envelopes, flat and ordered —
  no coalescing and no keying, so nothing is merged away on the assumption that a later envelope
  says everything an earlier one did. `emit()` must never block, since it runs inside the
  reconciler's lock (above), so an overflow **sheds the oldest** envelope rather than making the
  producer wait or fail. A shed is an `error`, throttled to the log interval below: an
  unbounded producer is the one path that could otherwise log without limit.
- **Age.** No envelope is attempted past `MAX_AGE_SECONDS = 30 * 60`, counted from the moment
  `emit()` queued it. The check runs at dequeue **and** at every ladder step, so it bounds the
  envelope in flight as well as those waiting: a sink that never returns holds no envelope forever,
  and a queue that drains on the sink's return delivers what is still current rather than replaying
  the whole outage. An envelope aging out mid fan-out abandons the URLs behind it too.

The backoff doubles from `BACKOFF_BASE_SECONDS = 0.5` and is capped at `BACKOFF_CAP_SECONDS = 60`.
It is held **per callback URL and across envelopes**, and resets to the base only on a `2xx`. That
is what "reset on success" buys in both directions: an envelope taken up behind one that aged out
keeps the 60 s cadence against a still-dead sink instead of climbing the outage again from 0.5 s,
while a sink that has recovered starts the next envelope at the base.

Head-of-line blocking is the intended shape, not a defect to design around. The queue stalls while
the sink is down and drains in order the moment it is back, so a burst on return is expected; what
makes it harmless is the sink's idempotency by `id` and the full-state snapshot every envelope
carries (below).

**The log has to stay readable across minutes of retrying.** A ladder logs one `warning` when it
starts failing, then one per `LOG_INTERVAL_SECONDS = 300` naming the attempt count and the elapsed
time, and one more when the envelope finally lands. A drop — aged out, shed, or the `4xx` below —
is an `error`.

**Shutdown interrupts rather than waits.** `stop()` runs on the event-loop thread in the lifespan
teardown ([startup-and-daemons.md](../architecture/startup-and-daemons.md)), and with no attempt
limit an in-flight ladder no longer ends by itself. The stop event is watched by both the idle queue
wait and the backoff wait, so a ladder mid-backoff ends at once and whatever is still queued is
abandoned. The one thing it cannot interrupt is a `POST` already in flight; the join covers that for
`POST_TIMEOUT_SECONDS`, and a thread still alive after it is logged rather than silently abandoned.

### One class of answer skips the ladder entirely

A `4xx` other than `408`/`429` drops the envelope on the **first** response, logged at `error` with
the status. Those two mean *later*; every other
`4xx` is a verdict on the request as posted, and retrying cannot change a verdict. What makes that
worth a special case is the rollout skew window — a newer bot answering `400 malformed event` to a
surviving older controller replica ([deploy-hazards.md](../../../docs/operations/deploy-hazards.md))
— where the first envelope would otherwise hold the queue for its full 30 minutes and the ones
behind it would age out unsent, on an answer fixed in advance. The cost is deliberate and is paid
per drop: the bot rolls under `Recreate` (D141), so there is one bot version live at a time and a
`4xx` is the verdict of the only endpoint there is — the envelope is dropped on that first response,
and per D024 the loss leaves a stale card until that env's next event.

### No event store, and no replay (D024)

There is no server-side event store: the bot reconciles from `GET /environments`, and an event is an
accelerator over that, never the system of record. That is what every drop above falls back to —
shed, aged out or `4xx`ed alike. Each envelope carries a uuid `id` so a redelivery is a no-op for
the sink, and because every envelope is a full-state snapshot, duplicates and reordering are
self-correcting (D025 — the wire shape and its present-but-null serialization are contracts-owned,
[conventions.md](../../../packages/kubecoder-contracts/docs/conventions.md)).
