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

The refreshed status has **two more consumers**, after the reconcile and each on its own hop off the
loop. A worker reporting `awaiting-identity` is handed its SSH host identity there and then, so a pod that
came up without a key is reachable within a poke rather than within the renewal loop's tick
([ssh-host-identity.md](../state/ssh-host-identity.md)), and one reporting `awaiting-certificate` its
HTTPS certificate in the same way ([https-certificates.md](../state/https-certificates.md)). Each reads
the entry the refresh just seeded and acts on nothing else, so a poke about a session or a setup step
costs no CA call. A pulled
session set lands in the cache and nowhere else, and what a stopped env reports instead is the
worker's own registry ([status-derivation.md](../state/status-derivation.md)). The one thing this
path writes to disk is the env's last activity ([below](#the-environments-last-activity)).

Like every other step on this path they are contained — the refresh never raises.

The poke exists because nothing else would notice an in-pod status change: the
[watch](../state/watch.md) sees no Kubernetes event for it, only the slow periodic resync, so the
worker pokes over the channel the controller already holds open. The producers fire it as the
`/status` document moves (D126 — the producer list is the worker's
[notifications doc](../../../worker/docs/api/notifications.md) to own), which includes a Claude **turn
boundary**, since a session's derived title, last activity and `working` move with one. That is the
cadence this controller pays: a poke at each end of a turn, per session, each answered by one
`/status` pull. The change gate
turns any
resulting projected change into a pushed frame ([change-reconciler.md](change-reconciler.md), D166), so the operator's card
stays fresh during normal operation rather than just the setup line.

## This channel owns the worker-status cache entry

The cache entry's presence *is* the projection's rule for worker-derived detail
([status-derivation.md](../state/status-derivation.md)), so every **write** and every **eviction**
happens here. Reads are unrestricted — the projection is one, and so are the host-identity pass and the
HTTPS certificate pass, which walk the entry set precisely because it is the running-and-reachable set:

- **Seeded on connect** — the subscriber pulls `/status` immediately after the stream establishes,
  so a setup that completed before the subscriber attached, or a short setup whose pokes were all
  missed, still projects fresh detail.
- **Refreshed on every poke**, through the same pull-then-reconcile path. What the poke delivers is
  decided downstream: each stream's gate compares the refreshed projection against the last one it
  published and pushes a frame on a difference ([change-reconciler.md](change-reconciler.md), D166); a pull that changes
  nothing pushes nothing.
- **Evicted whenever the env leaves running-and-reachable** — the env stops, the pod goes away, the
  stream drops, the target stops resolving, the pull itself fails, or the controller shuts down.
  Eviction on env departure is
  unconditional, even when no subscriber task exists, so an env that went unreachable before ever
  establishing a stream leaves nothing behind. Stale worker detail projected as fresh is worse than
  no detail at all.

## The environment's last activity

This path records each env's last use (D287,
[env-activity.md](../../../docs/architecture/env-activity.md)) into its `metadata.json`, through
`MetadataStore.record_activity`, which only ever moves it forward
([metadata-record.md](../state/metadata-record.md#the-last-activity)):

- **Every pull folds in the worker's `activity.lastUsedAt`**, before the entry is set and before the
  reconcile, so the reconcile projects the record the pull moved. The worker's value is process
  memory and can move back; the record cannot.
- **Every eviction of an entry that said the env was in use records the eviction's own moment**: the
  use ran at least that long, and the controller can no longer see it. Every eviction site comes
  through one `_evict` — the env leaving running (`_drop`, which cancels the env's subscriber task
  before its first await, so the task cannot re-seed the entry behind it), the stream dropping, the
  target not resolving, the pull failing, and the shutdown, which covers an env in use whose pod the
  boot upgrade roll restarts before the next controller's first pull. An entry that was not in use
  records nothing, so a restart is never read as use.
- **An in-use eviction then reconciles**, because it has taken the env out of use and no eviction
  site reconciles after it on its own. The reconcile runs whether or not the share took the write,
  and is contained: the subscriber evicts outside its own failure handling, and a raise there would
  end the env's subscriber task.
- **A write the share refuses is logged** and costs that one instant; the pull or the eviction it
  rides on carries on.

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
needs no lock. It actively re-dials every already-running env at startup, and at shutdown cancels
and joins every task under a bounded wait, then evicts every entry left.

A change that arrives with no live loop to hop onto — before the manager has started, or once the
lifespan's loop has closed — is dropped, and so is one whose loop closes in the window between that
check and the `call_soon_threadsafe` itself. The watch runs on daemon threads that
[nothing joins](../state/watch.md), so a poke can still arrive after shutdown; a change nobody is
left to schedule is a no-op, not an error.

Every collaborator (stream source, the notification forward, the blocking resolve, sleep, backoff) is
injected, so the whole subsystem runs in tests with no network and no live event loop.
