# Lifecycle events (surface ②)

The controller pushes lifecycle events to the bot's callback sink (`events.py`). Two collaborators
split the job: a reconciler that decides *what* to emit, and an emitter that delivers it.

## The reconciler — the single emit chokepoint

`EventReconciler` turns env **state changes** into events. The watch and the lifecycle service both
call `reconcile(env_id)` after they change an env; it re-derives the env and emits on a change. Emit
**only** through this reconciler — never construct an envelope in a service. It tracks three triggers
per env, each advancing its remembered value only when it actually emits:

- **status transition** — the env's [derived status](../state/status-derivation.md) differs from the
  last emitted one → the matching event (`ready`/`started`/`stopped`/`error`/the transients). A resume
  reaching ready is `started`, a first build reaching ready is `ready`.
- **involuntary restart** — a running env whose pod restart fingerprint (restart count + reason + exit
  code) advanced → a `restarted` event, even though the status stayed `running`. The fingerprint is
  taken from the controller's own `LivePod` (via `EnvironmentStore.live_pod`), **not** from the
  projected `Environment`: the reason reaches consumers only as issue-channel prose, which carries no
  discriminator to branch on, so a trigger that must *decide* reads the structured value at source.
- **setup-status change** — the projected `setup` value changed (e.g. an advancing setup line on a
  `running`→`running` env) → a re-render of the env detail (D097/D092). A status-transition event on the
  same pass already carries the fresh setup, so a redundant setup event is suppressed within the pass.

Every envelope's `data` is the **full `Environment`** the store projects, so anything the projection
assembles rides into surface ② for free — including the [issues channel and
`cleanupPending`](../state/status-derivation.md), with no event-side assembly step and no second
definition of the channel to keep in sync. The channel adds **no trigger of its own**: an envelope
carries whatever it held the moment an existing trigger fired. A bring-up failure and an involuntary
restart each already move one (the status transition and the restart fingerprint respectively), but a
change confined to live dead-weight detection moves none, so it reaches a consumer on the next event
rather than announcing itself.

`environment.deleted` is emitted directly (the folder is gone, so it can't be re-derived). On startup
the reconciler **baselines** current statuses and fingerprints **without** emitting, so a controller
restart doesn't re-announce every running env. `agent.notification` events are re-emitted from the
worker notification stream (see [notifications.md](notifications.md)) and are not status transitions, so
they hold no lock and touch no remembered state.

## The emitter — at-least-once fan-out

`EventEmitter` is a queued, retried `POST` of each envelope to every callback URL with
`Authorization: Bearer <callback-secret>`. A background daemon thread drains the queue so a slow or
failing sink never blocks the watch or the request path. Each event carries a uuid `id`, so a
redelivery is a no-op for the sink (idempotent); delivery is retried with backoff, then dropped. There
is **no server-side event store or replay** — the bot reconciles via `GET /environments` (D024), and
events carry full-state snapshots so duplicates and reordering are self-correcting (D025, owned by the
[contracts](../../../packages/kubecoder-contracts/docs/index.md); present-but-null serialization is
D083).
