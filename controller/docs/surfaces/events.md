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
  the projected `Environment`: the reason reaches consumers only as issue-channel prose, which
  carries no discriminator to branch on, so a trigger that must *decide* reads the structured value
  at source. The gate is `running` **and** a live pod carrying a restart reason; because the
  fingerprint advances only on an emit, an advanced fingerprint first seen while the env is not
  running stays pending, and the later running reconcile fires it exactly once.
- **Detail re-render** (`_last_detail`) — one value-comparison over a per-env tuple of the projected
  env-detail fields: `setup`, `status_reason`, the tunnel state and url, the session state,
  `issues` and `cleanupPending` (D166, below) → one `environment.updated` carrying the full
  refreshed detail. This is what keeps the card moving where the status is pinned — an advancing
  setup line on a `running`→`running` env (D097), the curated bring-up phrase (`Downloading
  <image>` → `Starting pod`) during a long image pull, the tunnel coming up, a session opening or
  dying, an issue appearing.

`None` is a valid tracked value throughout the detail tuple — a stopped or unreachable env has no
worker-status cache entry and projects no setup, session or tunnel detail. Absence is a state, not
a missing observation.

## One comparison over the projected env-detail fields (D166)

The detail trigger is a **single comparison**, not a per-field trigger enumeration. Each field used
to earn its own copy-pasted trigger block (D092 added `setup`, then `status_reason`), so a projected
field with no block of its own was silently undeliverable: D126 widened the worker's *sending* side
to the whole `/status` document while nothing widened the receive side, leaving the tunnel-active
transition to freshen the controller's cache and emit nothing — the card kept offering "Start
tunnel" until a manual re-render (#233). The collapsed gate widens D092 and completes D126 on the
receive side: **every** projected env-detail field is in the tuple, so the next projected field
joins a comparison instead of needing a block someone forgets to write.

Name the set accurately — never "the worker-status projection". Four members are
worker-status-derived (`setup`, tunnel state, tunnel url, session state); `status_reason`, `issues`
and `cleanupPending` are pod/metadata-derived.

Tracking `issues` and `cleanupPending` **overrules D165's rule that the issues channel adds no
trigger of its own** ([below](#the-envelope-carries-the-whole-projection)). It also means the gate
compares assembled **prose**, which stays quiet across repeat reconciles only because an unchanged
env re-derives an identical list: live entries carry no `time` and the ordering is fixed (CT-34).
That dependency is pinned both ways — a test that a repeat reconcile of an unchanged env with a
non-empty `issues` stays quiet, and the comment at the tracked-tuple site — because an entry that
ever embedded a count, an age or any per-read-varying value would turn the gate into a spammer.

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
overwrite the typed event's header word with the plain status word. The restart term is the
standard path, not a corner: a pod restart writes its `Pod restarted` warning into the very
`issues` list the tuple compares, off the same `LivePod` the fingerprint reads, so without the rule
every first restart would drop the card's "Restarted" word on the same pass that earned it. The
remembered tuple is advanced regardless of the suppression, so the next reconcile stays quiet
rather than firing the swallowed re-render late.

Every emit happens after the reconciler's lock is released, in the order restart → transition →
detail.

## Baselining, first sight, and disappearance

`baseline()` records the current status, restart fingerprint and detail tuple for every env
**without** emitting, so a controller restart or a watch resync does not re-announce every running
env. The fingerprint and the detail tuple meeting an env they have never seen seed the same way —
the first cluster observation is that env's baseline — while the status transition is what
announces a brand-new env in the first place. When `reconcile` finds the env gone, all three
memories are dropped.

## Deleted and agent-notification are emitted directly

`environment.deleted` cannot be re-derived — the env folder and its `metadata.json` are gone by the
time it fires — so the display name is captured at delete-request time and threaded through
teardown. `agent.notification` re-emits a worker notification verbatim
([notifications.md](notifications.md)); it is not a status transition, so it holds no lock and
touches no remembered state, and the env still exists, so its name is read from the durable record.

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
request path. Each URL is retried independently — five attempts, exponential backoff from 0.5 s, so
~7.5 s of waiting — and then dropped.

**One class of answer skips the ladder entirely**: a `4xx` other than `408`/`429` drops the envelope
on the **first** response, logged at `error` with the status. Those two mean *later*; every other
`4xx` is a verdict on the request as posted, and retrying cannot change a verdict. What makes that
worth a special case is the rollout skew window — a newer bot answering `400 malformed event` to a
surviving older controller replica ([deploy-hazards.md](../../../docs/operations/deploy-hazards.md))
— where the whole burst would otherwise spend the full ladder per envelope on an answer fixed in
advance. A `3xx` is not special-cased and redirects are not followed, so a redirect answer takes the
ladder like any other non-`2xx`. The cost is deliberate and is paid per drop: while a bot rollout has
two pods behind the Service, an envelope one of them rejects and the other would have accepted used
to get up to five draws across the two endpoints and now gets one — and per D024 each loss leaves a
stale card until that env's next event.

There is **no server-side event store and no replay** (D024): the bot reconciles from
`GET /environments`, and an event is an accelerator over that, never the system of record. Each
envelope carries a uuid `id` so a redelivery is a no-op for the sink, and because every envelope is
a full-state snapshot, duplicates and reordering are self-correcting (D025 — the wire shape and its
present-but-null serialization are contracts-owned,
[conventions.md](../../../packages/kubecoder-contracts/docs/conventions.md)).
