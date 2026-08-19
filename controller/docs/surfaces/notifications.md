# The worker notification stream (surface ③, server→client)

The controller is a long-lived **SSE subscriber** to each running env's worker `GET /notifications`
stream (`notifications.py`, D074). It dials in as the SSE *client*, so D002 still holds — no
worker→controller call is introduced; the worker only pushes on a stream the controller opened. The
buffered leg of the same surface is [worker-client.md](worker-client.md); where the subscription
manager sits in the lifespan is
[startup-and-daemons.md](../architecture/startup-and-daemons.md).

## Three forwards

- **`notification`** → re-emit the message verbatim as the surface-② `agent.notification` event,
  through the [event reconciler](events.md) chokepoint. A forward with no message is logged and
  dropped.
- **`status-changed`** → a payload-less poke that drives a **cache invalidation plus a `/status`
  re-pull** (D097): the controller re-pulls the worker's `GET /status` into the in-memory
  `WorkerStatusCache`, then reconciles so the env detail re-renders. The poke is never the data
  source — the data is always the pull — because the worker's daemon state is private and reachable
  only through its own endpoints (D099).
- **`clear`** → drive the session `clear` for the named session. A clear that fails is logged and
  dropped — a mapped problem at `warning`, anything else with its traceback — and never propagates,
  because a subscriber that died on it would stop re-rendering the env entirely.

The poke exists because nothing else would notice an in-pod status change: the
[watch](../state/watch.md) sees no Kubernetes event for it, only the slow periodic resync, so the
worker pokes over the channel the controller already holds open. Every producer of the `/status`
document fires it from its own state writer (D126 — the producer list is the worker's
[notifications doc](../../../worker/docs/api/notifications.md) to own), and the reconciler's detail
comparison turns any resulting projected change into a re-render ([events.md](events.md), D166), so
the operator's card stays fresh during normal operation rather than just the setup line.

## This channel owns the worker-status cache entry

The cache entry's presence *is* the projection's rule for worker-derived detail
([status-derivation.md](../state/status-derivation.md)), so every write and every eviction happens
here:

- **Seeded on connect** — the subscriber pulls `/status` immediately after the stream establishes,
  so a setup that completed before the subscriber attached, or a short setup whose pokes were all
  missed, still projects fresh detail.
- **Refreshed on every poke**, through the same pull-then-reconcile path. What the poke delivers is
  decided downstream: the reconciler compares the refreshed projection against its remembered
  detail tuple and emits `environment.updated` on a difference ([events.md](events.md), D166); a
  pull that changes nothing emits nothing.
- **Acknowledged back to the worker** when the status just cached is one the worker marked final
  (`setupFinal`). The acknowledgement follows the cache write, and it is what releases the worker's
  in-pod setup-progress level, so the in-pod extension's one-shot read of `Environment.issues` is
  ordered behind the controller genuinely holding the status
  ([the worker's half](../../../worker/docs/api/setup-progress-channel.md), D213). A pull that failed
  acknowledges nothing and a failed acknowledgement is logged and dropped, so the level stays
  `running` until the next successful pull acknowledges again.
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

Every collaborator (stream source, emit and clear sinks, the blocking resolve, sleep, backoff) is
injected, so the whole subsystem runs in tests with no network and no live event loop.
