# Notifications (surface ③, server→client)

The controller is a long-lived **SSE subscriber** to each running env's worker `GET /notifications`
stream (`notifications.py`, D074). It dials in as the SSE *client*, so D002 still holds — no
worker→controller call is introduced; the worker only pushes on a stream the controller opened.

## What the worker pushes

Three forward kinds, each handled by `NotificationSubscriber`:

- **`notification`** → re-emit the message verbatim as the surface-② `agent.notification` event,
  through the [event reconciler](events.md) chokepoint.
- **`env-changed`** → a payload-less poke: re-derive and re-render the env detail by running
  `EventReconciler.reconcile` (D097). This exists because nothing else drives a reconcile during a
  stable-pod setup window — the [watch](../state/watch.md) sees no Kubernetes event for a worker
  status-file write, only the slow periodic resync — so the worker pokes over the channel the
  controller already subscribes to, making per-step setup re-render prompt.
- **`clear`** → drive the session `clear` for the named session
  ([worker-client.md](worker-client.md)).

## Lifecycle

`NotificationSubscriptionManager` owns one subscriber `asyncio` task per running env on the lifespan
event loop. It learns of running-env changes from the watch's single `on_change` hook (composed
alongside the reconciler in [wiring](../architecture/wiring.md)) via a thread-safe wake onto the loop,
actively re-dials every already-running env on startup, and cancels + joins all tasks at shutdown under
a bounded wait. Each subscriber resolves its `(pod IP, token)` off-thread, parses the SSE line-by-line
(httpx doesn't parse SSE), dispatches each frame, and reconnects with bounded exponential backoff; a
dedicated streaming client with a finite read timeout (≈3× the worker's keepalive) means a stalled or
half-open stream trips a reconnect rather than hanging. All collaborators are injected, so it runs with
no network and no live loop in tests.
