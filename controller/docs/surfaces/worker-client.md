# The worker client (surface ③ outbound)

The controller's south-bound calls into a per-env worker go through `WorkerClient` (`worker_client.py`).
The worker serves a small control API on a dedicated in-pod port (`44555` — high/reserved so it never
collides with a catalog or app port, D063), on the pod IP, and every request carries the per-env
control token as a bearer (D004 — see [auth.md](../architecture/auth.md)).

## What it's for, and what it isn't

The controller reaches the worker only for things that must happen **while the pod runs and return a
result** — the code-tunnel proxy, the sessions proxy, and a `/status` read. It does **not** poll the
worker for env state; that comes from the [watch](../state/watch.md), keeping the control plane
single-directional (D002). The proxy services (`tunnel.py`, `sessions.py`) follow one shape: resolve
the env's `(pod IP, control token)` off the event loop (the env must be `running`, else `409`; the
token is read back from the env Secret since the controller keeps no copy), then `await` the async
`httpx` call. The tunnel `url` the worker returns is rewritten to the https redirect link before it
leaves the controller (D089 — see [api-boundary.md](../architecture/api-boundary.md)).

## Error mapping

A transport failure (connect refused, timeout, DNS) becomes `WorkerUnreachable`, which the API layer
maps to `502 worker_unreachable`; a missing pod IP or control token is the same `502`. A non-2xx from
the worker propagates as its status. This is the only place controller→worker HTTP lives; routes call
typed service methods, never raw `httpx`.
