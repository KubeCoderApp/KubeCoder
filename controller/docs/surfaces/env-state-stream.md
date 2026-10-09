# The per-env pushed environment state (surface ①)

`GET /environments/{envId}/state` hands a client inside an env's pod that env's whole `Environment`:
one SSE frame the moment the stream opens, and the whole state again on every change. `EnvStateHub`
(`env_state_stream.py`) is the fan-out behind it. The fleet-wide shape of the same idea, for a named
client rather than an env pod, is [fleet-stream.md](fleet-stream.md). The route carries no state of its own — it opens a
subscriber and streams what the hub hands it, or refuses with problem+json before the first byte for
an env the controller cannot project.

It is authorized by the `read` self-action, the same one `GET /environments/{envId}` carries: the
stream serves the same resource, and a second verb would be a second name for one capability
([auth.md](../architecture/auth.md), [route-inventory.md](../architecture/route-inventory.md)). The
frame shape, the keepalive and the coalescing contract are the wire's
([`api/controller-api.md`](../../../docs/api/controller-api.md)); what follows is the
machinery that satisfies them.

## The state is pushed from the one change chokepoint, never observed (D216)

The hub observes nothing. It is fed by the [change chokepoint](change-reconciler.md), which is already the
controller's single answer to "did this env change?", and is handed **every** projection that
reconciler derives. `baseline()` publishes too: that pass is what gives a subscriber attached before
the watch's first sync its snapshot. Both branches that find an env gone — `reconcile`'s vanished
projection and the delete path's `forget` — make the hub forget it, so nothing can serve a departed
env's last state to a later connect. A projection that vanished because the record could not be
*read* is not one of them: that arm confirms the record is off the share before it forgets anything
([change-reconciler.md](change-reconciler.md)).

A poller, a timer or a diff of the hub's own over the store would be a **second** answer to that
question, which is the thing the chokepoint exists to prevent. What the hub does keep is its own
**change gate**: it compares the whole `Environment` it was handed against the last one it published
for that env and suppresses an unchanged one (D166, [change-reconciler.md](change-reconciler.md)). It costs no new
observation, because it runs over a projection already derived.

What being fed from the chokepoint does **not** widen is *when* the hub looks: it sees a projection
only when something drives a reconcile.

## The two routes nothing else would reconcile drive their own (D222)

A route whose effect reaches no reconcile by any path leaves an attached client on a stale value
until some unrelated cause fires one. Two of the [mutating routes](../architecture/route-inventory.md)
are in that position, because neither writes a Kubernetes object nor moves a worker status:
`POST /environments/{envId}/rename` writes `metadata.json` alone
([operations.md](../lifecycle/operations.md)) and `POST /environments/{envId}/repos/cleanup` only
deletes copies on the share ([shared-repos.md](../state/shared-repos.md)). Each calls `reconcile`
itself, so its change rides a frame as it lands — a rename reaches an attached client's display
name, and a cleanup clears the dead-weight warning a VS Code window renders off this stream. The
Both also ride the [fleet stream](fleet-stream.md), since the change gate behind each is the whole
projection.

Neither call is gated on its route's happy path. The rename's runs inside the persist phase, ahead
of the best-effort worker push whose every failure is swallowed — precisely the case where the pod's
runtime file is stale and the pushed record is the correct copy. The cleanup's runs once,
unconditionally, after the delete loop, so it covers the `409` arm as well as the success arm: the
removals are not transactional and a refusal leaves the others already deleted.

Everything else that changes an env reaches a reconcile already — the lifecycle service calls one
explicitly, and the worker's `status-changed` poke drives one for what shows up in worker status
([notifications.md](notifications.md)). What still reaches a client late is a change no route made
at all: an edit to the env's on-disk config that no restart follows moves the projection only on the
next reconcile from any cause, at the latest on the watch's periodic relist-and-replay
([watch.md](../state/watch.md)).

## Publishing must not block, because the reconciler's lock is held across it

`publish` runs inside `reconcile`'s single global lock — held across this hub's publish and the fleet
hub's alike, where a stall would hold up every env's rendering ([change-reconciler.md](change-reconciler.md)). So a publish
is O(subscribers) reference writes plus one
`loop.call_soon_threadsafe` per subscriber, and nothing about its cost depends on whether any
subscriber is draining.

Each subscriber holds a **coalescing slot**, not a queue: a publish overwrites whatever that
subscriber has not sent yet. Latest-wins loses no information because every frame carries the full
state — and it is what keeps a client that stopped reading from either backing up unboundedly or
stalling the publisher. The consequence is a wire contract: there is no replay, no resume cursor and
no frame identity, so a client that missed frames is *caught up*, never backfilled.

The publisher is never the event loop's own thread — the reconciler's callers arrive on watch
threads and on anyio worker threads — which is why the wake crosses the boundary through
`call_soon_threadsafe`, the same hop the [notification manager](notifications.md) makes. A stream
that outlives the lifespan can find that loop closed; the wake drops silently rather than raising
into the reconciler.

## The connect snapshot is the whole recovery path

There is no event store and no replay (D024), so the snapshot a stream opens with is the only way a
client recovers what it missed — which is what makes a reconnect self-healing, and what lets the
consumer hold no state read beside the stream. It is the one thing this route does that the
fleet-wide one does not: there, the client's own `GET /environments` is the reconcile.

That makes registration and the choice of snapshot **one critical section** under the hub's lock: a
projection published after the snapshot reaches the new subscriber, and none published before it can
arrive behind it. In the steady state the snapshot is simply the last projection published for that
env, so an attach reads nothing from disk at all.

The cold path is the one exception: before any projection has reached the hub for that env — before
the watch's first sync — the hub projects the env from the store, and it does so **outside** the
lock, because `publish` waits on that lock and must never wait on a disk read. A publish that
overtakes the read wins it, and nothing is lost: the difference the read saw first is itself a
change, and the reconcile it fires has not published yet, so the now-registered subscriber receives
it. A cold read that projects no env is what produces the route's refusal, and leaves nothing
registered. That read is `store.get`, whose `None` is an absent record and an unreadable one alike,
so the route splits it exactly as `GET /environments/{envId}` does — `404` only where the share holds
no record, `503 environment-unreadable` where it holds one that would not read, through the helper
both routes share
([reconcile-from-cluster.md](../state/reconcile-from-cluster.md#a-read-fault-is-a-degradation-not-a-departure)).

## A second consumer, which writes no frames

The subscription and the SSE framing are two things. `subscribe()` attaches a subscriber and hands
back it and its connect snapshot; `open()` is that plus the byte generator, and it is what the route
takes. A held ① [`wait=ready|settled`](../../../docs/api/controller-api.md) call takes `subscribe()`
directly (`env_wait.py`): it reads each projection off the coalescing slot with `take()` and answers
with the projection itself rather than writing frames — its `lastEnvActivity` re-read at the reply,
because an in-use env's projection holds the instant it was handed over
([change-reconciler.md](change-reconciler.md#an-in-use-envs-instant-is-not-a-change)) — so it owns
its own `unsubscribe()` where the
generator does its own detach. A held wait is therefore one more subscriber in the fan-out above,
and a stream and a wait watching one env read the same projections from the same publisher.

`poke(env_id)` is the one wake that carries **no** projection — the lifecycle gate's last
outstanding job for that env has finished ([change-reconciler.md](change-reconciler.md)'s
`job_settled`). It moves no change gate and publishes nothing, so a stream subscriber woken by it
takes an empty slot and writes nothing at all; only the wait acts on it, by re-reading the gate.

## Many subscribers, and an idle stream

Any number of clients in one pod may hold their own streams — several VS Code windows attach to one
environment — and the fan-out is per subscriber, not per env. The last subscriber to leave takes its
env's subscriber set with it, so a departed client leaves no bookkeeping behind.

An idle stream writes a `: keepalive` comment line every 20s. The pod's nginx caps `location /` at a
read timeout of 65 minutes ([controller-ingress.md](../../../docs/platform/controller-ingress.md)),
so a stream with no keepalive of its own would be dropped there; 20s is the interval the worker's own
SSE channels use, which is what the in-pod reader already treats as a healthy idle stream rather than
a drop.

## Server-originated, unlike the passthrough route

This hub and the [fleet stream](fleet-stream.md) are the streams whose frames the controller
**composes**. The session-response route is a byte passthrough of a worker stream
([worker-client.md](worker-client.md)), so it needs no fan-out, no snapshot and no change gate —
nothing there is the controller's to decide. Reach for a composing hub when a surface-① route must
push controller-owned state; reach for the passthrough's shape when the bytes are already someone
else's.
