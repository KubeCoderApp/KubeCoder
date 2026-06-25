# Authentication

KubeCoder authenticates each hop independently with its own bearer token; tokens are never shared
across hops (the system-wide scheme is in [wire-surfaces](../../../docs/architecture/wire-surfaces.md)).
This doc covers the controller's two ends.

## Inbound — surface ①

`auth.py` builds a FastAPI dependency that enforces `Authorization: Bearer <api-token>` on every
route except the health probes and `tunnel/open`. The expected token is `settings.api_token` (the
ESO-materialised `KUBECODER_API_TOKEN`). The compare is **constant-time** (`secrets.compare_digest`),
and a controller with **no** token configured rejects everything — there is no "open when unset"
fallback. A missing or malformed `Authorization` header, or a wrong token, is a `401 unauthenticated`
problem (see [errors.md](errors.md)).

The unauthenticated routes are deliberate: `/healthz` and `/readyz` are Kubernetes probes, and
`GET .../tunnel/open` is a tappable operator link whose no-leak design is covered in
[api-boundary.md](api-boundary.md).

## Outbound — surfaces ② and ③

- **Events (②)** — the emitter sends the callback secret as a bearer to each sink (see
  [events.md](../surfaces/events.md)).
- **Worker (③)** — the controller calls the worker with the **per-env control token** (D004), read
  back from the env's Secret at call time (the controller mints it at bring-up but keeps no copy —
  there is no database). The control API runs on a private in-pod port, never the env's LB IP, so it
  is unreachable from outside the pod network; see [worker-client.md](../surfaces/worker-client.md).
