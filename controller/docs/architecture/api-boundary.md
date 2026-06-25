# The REST API as the boundary

The controller's inbound REST API (surface ①) exists to force **all** orchestration through one
clean, testable boundary (D043). It is not there to enable extra frontends — a future MCP adapter
being a cheap second client is a *consequence* of the boundary, not its justification. Nothing
orchestrates an environment except by calling this API.

## The routes are thin

`create_app(context)` (`app.py`) defines every route, and each one delegates straight to a service on
the `ControllerContext` and returns a `kubecoder_contracts` wire model — a route holds no business
logic (see [wiring.md](wiring.md) for the layering). Blocking work (the `kubernetes` client, disk)
runs off the event loop via `anyio.to_thread`; see [concurrency in wiring.md](wiring.md).

The surface:

- **environments** — `GET /environments` (filter by `status`/`repo`), `GET /environments/{id}`,
  `POST /environments` (create), `POST .../stop`, `POST .../start`, `DELETE .../{id}`,
  `POST .../reset`, `POST .../sync`.
- **code-tunnel** — `POST/GET/DELETE .../tunnel` proxy to the worker, plus the unauthenticated
  `GET .../tunnel/open` redirect (below).
- **sessions** — `GET/POST .../sessions`, `DELETE .../sessions/{name}`, `POST .../sessions/{name}/clear`
  (proxied to the worker; see [worker-client.md](../surfaces/worker-client.md)).
- **repos** — `GET /repos` (+ `?q=` search), `GET /repos/recent` (see
  [repo-discovery.md](../config/repo-discovery.md)).
- **profiles & capacity** — `GET /profiles`, `GET /capacity`.
- **health** — `GET /healthz`, `GET /readyz` (the only unauthenticated routes besides `tunnel/open`).

## Status codes & the async shape

Provisioning and teardown are asynchronous: `create`/`delete`/`reset` answer a fixed **202 Accepted**
with the env in its pending state and a `Location` header on create; `stop`/`start` answer **200** if
the env is already in the target state, else **202** (idempotent). The terminal outcome arrives as a
surface-② event and is always observable by polling. The one synchronous refusal is the admission
gate (409 — see [admission.md](../lifecycle/admission.md)). Errors are problem+json (see
[errors.md](errors.md)).

## The tunnel-open redirect (D089)

`GET /environments/{id}/tunnel/open` is deliberately **unauthenticated** (it joins `/healthz` and
`/readyz`): it is a tappable https link the operator opens from Telegram, which **307-redirects** to
the worker's raw `vscode://` deep link. The controller rewrites the *surfaced* tunnel URL to this
https link at the route layer and in the env projection, but the live tunnel value stays the raw deep
link, so the redirect target is the deep link and never loops back through this route. Every
non-redirect outcome — unknown env, stopped, unreachable, no tunnel — collapses to a **bare 404 with
no body**, so an unauthenticated caller cannot tell those cases apart (no information leak); a genuine
bug still surfaces as a 500. The worker half of D089 (the deep link itself) lives in the worker docs;
the bot half is in [bot Open/Start control](../../../bot/docs/ux/tunnel.md).
