# Wiring & concurrency

How the controller is assembled and how it keeps blocking work off the event loop. There is one
composition root and a strict request → service → infrastructure layering; the threading rules below
are what keep an async FastAPI app safe in front of a synchronous Kubernetes client.

## The composition root

`build_context(settings, config, k8s)` (`context.py`) constructs every collaborator once and returns
a `ControllerContext` dataclass holding them; `main.py` builds it at startup and `create_app` shares
it across every request. Tests build the same shape from fakes. The layers it wires:

- **API layer** — `app.py` (routes, status codes, `Location`), `auth.py` (the bearer dependency),
  `errors.py` (the problem+json handler). Routes do no k8s/disk work directly.
- **Service layer** — `environment_service.py`, `sync_service.py`, `tunnel.py`, `sessions.py`,
  `repos.py`, `capacity.py`, `store.py` (the `Environment` projection), `podcomposer.py`,
  `storage.py`, the event `EventReconciler`, `recovery.py`, `pod_alive.py` (the pod-alive marker),
  `departure.py` (the uncommanded-departure detector), the `NotificationSubscriptionManager`.
- **Infrastructure layer** — `k8s.py` (the only place that touches the `kubernetes` client),
  `gitclient.py`, `worker_client.py`, `metadata.py`, `live.py` (the watch's cache), `watch.py`,
  the `EventEmitter`.

To add a dependency, thread it through `build_context` and the `ControllerContext` dataclass — never
reach for a global or a singleton.

## The concurrency model

The app is async FastAPI + uvicorn, but the `kubernetes` client and disk I/O are **blocking**. The
rule: run blocking work off the event loop with `anyio.to_thread.run_sync` *at the call site* — every
route that touches the store/k8s/disk does this (`app.py`), and the per-env worker proxies resolve
their target off-thread then `await` the async `httpx` call (`tunnel.py`, `sessions.py`). Never call a
blocking k8s/disk function directly from an `async def` route.

The long-lived subsystems run on their own threads or tasks, not the request path:

- the **watch** and the **event emitter** run on plain daemon threads (see
  [watch.md](../state/watch.md), [events.md](../surfaces/events.md));
- the **recovery loop** runs on a plain daemon thread (see [recovery.md](../lifecycle/recovery.md));
- the **notification subscribers** run as `asyncio` tasks on the lifespan loop (see
  [notifications.md](../surfaces/notifications.md));
- the **bring-up/teardown** work runs on a `ThreadPoolExecutor` (see
  [operations.md](../lifecycle/operations.md)).

The lifespan (`create_app`) starts them in a deliberate order — emitter, then the watch (which warms
the cache), then the one-shot recovery kick (after the cache is warm, so it can't mass-error healthy
envs) and the recovery loop, then the one-shot [upgrade roll](../lifecycle/upgrade-roll.md) (after the
warm too, or it would see every env pod-less and roll nothing; and before the subscribers, so they dial
the pods that will still be there), then the notification subscribers (the running set is now
derivable) — and tears them down in reverse, closing the shared `httpx` clients last.

`/readyz` reports the truth of this wiring: config loaded, k8s reachable, the env cache rebuilt by the
watch's initial sync, and the watch threads alive (`ControllerContext.readiness`).
