# Lifecycle events (surface ②)

How `events.py` turns an environment's changing state into the events the controller pushes to the
bot's callback sinks. The statuses it compares are derived in
[status-derivation.md](../state/status-derivation.md); the worker-push channel that drives a
re-render mid-run is [notifications.md](notifications.md).

Two collaborators split the job: `EventReconciler` decides *what* to emit, `EventEmitter` delivers
it.

## The reconciler is the single emit chokepoint

`reconcile(env_id)` is called by the watch's composed change hook and by the lifecycle service after
either changes an env. It re-reads the projected `Environment` and the controller's own `LivePod`,
compares them against what it remembers for that env, and emits on a difference. Emit **only**
through the reconciler — a service that builds its own envelope escapes every comparison below and
double-announces or announces nothing. Nothing else in the controller remembers an env's *previous*
value of anything, so "did it change?" has exactly one answer per process.

## The four re-render triggers

Each trigger holds its own per-env memory and advances it **only when the trigger resolves** — on an
emit, or on the within-pass dedup below. Advancing on observation instead would let a change first
seen in a state that cannot emit be swallowed silently.

- **Status transition** (`_last`) — the derived status differs from the last emitted one → the event
  that matches the new status: `ready`/`started`/`stopped`/`error`, plus the transients
  `provisioning`/`starting`/`stopping`/`deleting`. A resume reaching ready is `started`, a first
  build reaching ready is `ready` — told apart by the env's recorded op, not by the status.
- **Involuntary restart** (`_last_restart`) — a `running` env whose pod restart fingerprint
  (`restart_count`, restart reason, exit code) advanced → a `restarted` event, even though the
  status stayed `running`. The fingerprint is taken from `EnvironmentStore.live_pod`, **not** from
  the projected `Environment`: the reason reaches consumers only as issue-channel prose, which
  carries no discriminator to branch on, so a trigger that must *decide* reads the structured value
  at source. The gate is `running` **and** a live pod carrying a restart reason; because the
  fingerprint advances only on an emit, an advanced fingerprint first seen while the env is not
  running stays pending, and the later running reconcile fires it exactly once.
- **Setup change** (`_last_setup`) — the projected `Environment.setup` changed, e.g. an advancing
  setup line on a `running`→`running` env → a re-render of the env detail (D097).
- **`status_reason` change** (`_last_status_reason`) — the projected `Environment.status_reason`
  changed → a re-render. This is the curated bring-up phrase (`Downloading <image>` → `Starting
  pod`) or a recorded error's detail, so a long image pull keeps the operator's card moving through
  a stretch where the status itself is pinned at `provisioning`.

`None` is a valid tracked value for setup and for `status_reason` — absence is a state, not a
missing observation.

## A re-render rides the current status event, deduped within the pass

Setup and `status_reason` have no event types of their own: each emits the env's **current** status
event again, carrying the full refreshed detail. Within one pass the redundant ones are suppressed —
a status transition already carries fresh setup and `status_reason`, and a setup re-render already
carries fresh `status_reason`. The remembered values are advanced regardless of the suppression, so
the next reconcile stays quiet rather than firing the swallowed event late.

Every emit happens after the reconciler's lock is released, in the order restart → transition →
setup → `status_reason`.

## Baselining, first sight, and disappearance

`baseline()` records the current status and all three riders for every env **without** emitting, so
a controller restart or a watch resync does not re-announce every running env. A trigger meeting an
env it has never seen seeds the same way: the first cluster observation is that env's baseline. When
`reconcile` finds the env gone, all four memories are dropped.

## Deleted and agent-notification are emitted directly

`environment.deleted` cannot be re-derived — the env folder and its `metadata.json` are gone by the
time it fires — so the display name is captured at delete-request time and threaded through
teardown. `agent.notification` re-emits a worker notification verbatim
([notifications.md](notifications.md)); it is not a status transition, so it holds no lock and
touches no remembered state, and the env still exists, so its name is read from the durable record.

## The envelope carries the whole projection

Every envelope's `data` is the **full `Environment`** the store projects, so anything the projection
assembles — the issues channel, `cleanupPending`, worker-derived detail — rides into surface ② with
no event-side assembly step and no second definition to keep in sync. The consequence is that the
issues channel adds **no trigger of its own**: an envelope carries whatever it held the moment an
existing trigger fired. A bring-up failure moves the status and an involuntary restart moves the
fingerprint, but a change confined to live dead-weight detection moves none, so it reaches a
consumer on the next event rather than announcing itself.

## The emitter — at-least-once, unordered fan-out

`EventEmitter` queues each envelope and a daemon thread `POST`s it to every callback URL with
`Authorization: Bearer <callback-secret>`, so a slow or failing sink never blocks the watch or the
request path. Each URL is retried independently with exponential backoff and then dropped.

There is **no server-side event store and no replay** (D024): the bot reconciles from
`GET /environments`, and an event is an accelerator over that, never the system of record. Each
envelope carries a uuid `id` so a redelivery is a no-op for the sink, and because every envelope is
a full-state snapshot, duplicates and reordering are self-correcting (D025 — the wire shape and its
present-but-null serialization are contracts-owned,
[conventions.md](../../../packages/kubecoder-contracts/docs/conventions.md)).
