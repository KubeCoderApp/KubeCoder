# The pushed environment state (surface ①)

`GET /environments/{envId}/state` hands a client inside an env's pod that env's whole `Environment`:
one SSE frame the moment the stream opens, and the whole state again on every change. `EnvStateHub`
(`env_state_stream.py`) is the fan-out behind it. The route carries no state of its own — it opens a
subscriber and streams what the hub hands it, or raises `404` problem+json before the first byte for
an env the controller cannot project.

It is authorized by the `read` self-action, the same one `GET /environments/{envId}` carries: the
stream serves the same resource, and a second verb would be a second name for one capability
([auth.md](../architecture/auth.md), [route-inventory.md](../architecture/route-inventory.md)). The
frame shape, the keepalive and the coalescing contract are the wire's
([`api/controller-api.md`](../../../../KubeCoderSpecs/api/controller-api.md)); what follows is the
machinery that satisfies them.

## The state is pushed from the one change chokepoint, never observed (D216)

The hub observes nothing. It is fed by the [event reconciler](events.md), which is already the
controller's single answer to "did this env change?", and is handed **every** projection that
reconciler derives — including the ones surface ② suppresses or never emits on. `baseline()`
publishes too, though it is deliberately emit-free for surface ②: that pass is what gives a
subscriber attached before the watch's first sync its snapshot. Both branches that find an env gone
— `reconcile`'s vanished projection and `emit_deleted` — make the hub forget it, so nothing can
serve a departed env's last state to a later connect.

A poller, a timer or a diff of the hub's own over the store would be a **second** answer to that
question, which is the thing the chokepoint exists to prevent. What the hub does keep is its own
**change gate**: it compares the whole `Environment` it was handed against the last one it published
for that env and suppresses an unchanged one. That gate is wider than the reconciler's tracked detail
tuple (D166, [events.md](events.md)) — when a reconcile derives a projection whose only movement is
outside that tuple, a display name or a port or a service, the hub publishes it while surface ②
stays quiet — and it costs no new observation, because it runs over a projection already derived.

What being fed from the chokepoint does **not** widen is *when* the hub looks. It sees a projection
only when something drives a reconcile, so an operation that drives none reaches an attached client
on the next reconcile some other cause fires rather than on its own — the rename route is one
([the route table](../architecture/route-inventory.md)).

## Publishing must not block, because the reconciler's lock is held across it

`publish` runs inside `reconcile`'s single global lock, where a stall would hold up every env's card
rendering ([events.md](events.md)). So a publish is O(subscribers) reference writes plus one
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
consumer hold no state read beside the stream.

That makes registration and the choice of snapshot **one critical section** under the hub's lock: a
projection published after the snapshot reaches the new subscriber, and none published before it can
arrive behind it. In the steady state the snapshot is simply the last projection published for that
env, so an attach reads nothing from disk at all.

The cold path is the one exception: before any projection has reached the hub for that env — before
the watch's first sync — the hub projects the env from the store, and it does so **outside** the
lock, because `publish` waits on that lock and must never wait on a disk read. A publish that
overtakes the read wins it, and nothing is lost: the difference the read saw first is itself a
change, and the reconcile it fires has not published yet, so the now-registered subscriber receives
it. A cold read that finds no env is what produces the route's `404`, and leaves nothing registered.

## Many subscribers, and an idle stream

Any number of clients in one pod may hold their own streams — several VS Code windows attach to one
environment — and the fan-out is per subscriber, not per env. The last subscriber to leave takes its
env's subscriber set with it, so a departed client leaves no bookkeeping behind.

An idle stream writes a `: keepalive` comment line every 20s. The pod's nginx caps `location /` at a
660s read timeout ([controller-ingress.md](../../../docs/platform/controller-ingress.md)), so a
stream with no keepalive of its own would be dropped there; 20s is the interval the worker's own SSE
channels use, which is what the in-pod reader already treats as a healthy idle stream rather than a
drop.

## Server-originated, unlike the other streaming route

This is the controller's only stream whose frames it **composes**. The session-response route is a
byte passthrough of a worker stream ([worker-client.md](worker-client.md)), so it needs no fan-out,
no snapshot and no change gate — nothing there is the controller's to decide. Reach for this
module's shape when a surface-① route must push controller-owned state; reach for the passthrough's
when the bytes are already someone else's.
