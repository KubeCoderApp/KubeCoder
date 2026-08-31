# The worker notification stream (surface ③, server→client)

The controller is a long-lived **SSE subscriber** to each running env's worker `GET /notifications`
stream (`notifications.py`, D074). It dials in as the SSE *client*, so D002 still holds — no
worker→controller call is introduced; the worker only pushes on a stream the controller opened. The
buffered leg of the same surface is [worker-client.md](worker-client.md); where the subscription
manager sits in the lifespan is
[startup-and-daemons.md](../architecture/startup-and-daemons.md).

## Two forwards

- **`notification`** → forward the message verbatim onto the fleet stream's
  [notification channel](fleet-stream.md), through the [reconciler](change-reconciler.md). A forward with no
  message is logged and dropped.
- **`status-changed`** → a payload-less poke that drives a **cache invalidation plus a `/status`
  re-pull** (D097): the controller re-pulls the worker's `GET /status` into the in-memory
  `WorkerStatusCache`, then reconciles so the env detail re-renders. The poke is never the data
  source — the data is always the pull — because the worker's daemon state is private and reachable
  only through its own endpoints (D099).

The refreshed status has **two more consumers**, both after the reconcile and each on its own hop off
the loop:

- the pulled **session set** is handed to the durable linger record, which decides whether it is worth
  a write ([session-linger.md](../state/session-linger.md)). Its own hop, so the write never runs
  under the reconciler's lock — and after the reconcile, so the frame is out before the disk is
  touched;
- a worker reporting `awaiting-identity` is handed its SSH host identity there and then, so a pod that
  came up without a key is reachable within a poke rather than within the renewal loop's tick
  ([ssh-host-identity.md](../state/ssh-host-identity.md)). It reads the entry the refresh just seeded
  and acts on nothing else, so a poke about a session or a setup step costs no CA call.

Like every other step on this path they are contained — the refresh never raises.

The poke exists because nothing else would notice an in-pod status change: the
[watch](../state/watch.md) sees no Kubernetes event for it, only the slow periodic resync, so the
worker pokes over the channel the controller already holds open. The producers fire it as the
`/status` document moves (D126 — the producer list is the worker's
[notifications doc](../../../worker/docs/api/notifications.md) to own), which includes a Claude **turn
boundary**, since a session's derived title and last activity move with one. That is the cadence this
controller pays: a poke per turn per session, each answered by one `/status` pull. The change gate
turns any
resulting projected change into a pushed frame ([change-reconciler.md](change-reconciler.md), D166), so the operator's card
stays fresh during normal operation rather than just the setup line.

## This channel owns the worker-status cache entry

The cache entry's presence *is* the projection's rule for worker-derived detail
([status-derivation.md](../state/status-derivation.md)), so every **write** and every **eviction**
happens here. Reads are unrestricted — the projection is one, and so is the host-identity pass,
which walks the entry set precisely because it is the running-and-reachable set:

- **Seeded on connect** — the subscriber pulls `/status` immediately after the stream establishes,
  so a setup that completed before the subscriber attached, or a short setup whose pokes were all
  missed, still projects fresh detail.
- **Refreshed on every poke**, through the same pull-then-reconcile path. What the poke delivers is
  decided downstream: each stream's gate compares the refreshed projection against the last one it
  published and pushes a frame on a difference ([change-reconciler.md](change-reconciler.md), D166); a pull that changes
  nothing pushes nothing.
- **Evicted whenever the env leaves running-and-reachable** — the env stops, the pod goes away, the
  stream drops, the target stops resolving, or the pull itself fails. Eviction on env departure is
  unconditional, even when no subscriber task exists, so an env that went unreachable before ever
  establishing a stream leaves nothing behind. Stale worker detail projected as fresh is worse than
  no detail at all.

## The subscriber, and the manager that owns one per env

`NotificationSubscriber` runs one env: resolve `(pod IP, control token)` off-thread (the read
touches k8s and disk), open the stream, parse it line by line (`httpx` does not parse SSE), dispatch
each frame, reconnect with bounded exponential backoff that resets on a successful connect. A frame
that fails validation is skipped rather than fatal, and no failure kills the task — a subscriber
that died would silently stop re-rendering its env. Its client's read timeout is finite and set
above the worker's keepalive interval, so a stalled or half-open stream trips a reconnect instead of
hanging forever.

`NotificationSubscriptionManager` owns one subscriber `asyncio` task per running env on the lifespan
loop. It learns of running-env changes from the watch's single `on_change` hook, which only hops
onto the loop thread-safely — all task-map mutation and dialing happen on that one loop, so the map
needs no lock. It actively re-dials every already-running env at startup, and cancels and joins
every task under a bounded wait at shutdown.

A change that arrives with no live loop to hop onto — before the manager has started, or once the
lifespan's loop has closed — is dropped, and so is one whose loop closes in the window between that
check and the `call_soon_threadsafe` itself. The watch runs on daemon threads that
[nothing joins](../state/watch.md), so a poke can still arrive after shutdown; a change nobody is
left to schedule is a no-op, not an error.

Every collaborator (stream source, the notification forward, the blocking resolve, sleep, backoff) is
injected, so the whole subsystem runs in tests with no network and no live event loop.
