# The REST API as the boundary

The controller's inbound REST API (surface ①) exists to force **all** orchestration through one
clean, testable boundary (D043). It is not there to enable extra frontends — the north **MCP
adapter** (D151) being a cheap second client is a *consequence* of the boundary, not its
justification. Nothing orchestrates an environment except by calling this API.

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
- **sessions** — `GET/POST .../sessions`, `GET .../sessions/cwds` (launch-cwd candidates),
  `DELETE .../sessions/{name}`, `POST .../sessions/{name}/clear`
  (proxied to the worker; see [worker-client.md](../surfaces/worker-client.md)). The `POST` takes
  an optional body carrying the operator's chosen launch `cwd` (D104).
- **projects** — `GET .../projects` (the env-wide project list) and `POST .../projects/{verb}`
  (`setup`/`build`/`test`/`lint`, with an optional body naming one `project`; a body-less POST runs
  every component), a stateless per-env proxy of the worker's ③ project-command surface (D152; see
  [worker-client.md](../surfaces/worker-client.md)). A command that runs but *fails* is a `200`
  result with `ok=false`, not an HTTP error.
- **repos** — `GET /repos` (+ `?q=` search), `GET /repos/recent` (see
  [repo-discovery.md](../config/repo-discovery.md)).
- **profiles & capacity** — `GET /profiles`, `GET /capacity`.
- **catalog** — `GET /catalog`, the unauthenticated deploy-time catalog (services/toolchains/secret
  names/profiles) the in-pod `kc catalog` reads to author `config.yaml` (D182; [auth.md](auth.md)).
- **health** — `GET /healthz`, `GET /readyz` (Kubernetes probes).
- **logs redirect** — `GET /logs/{envId}` → the env's container logs in Headlamp (D171, below).

**Five** of the routes above are unauthenticated: the two health probes, which are machine-called,
the two browser-followed redirects `GET .../tunnel/open` and `GET /logs/{envId}`, and `GET /catalog`
— which is neither a probe nor a redirect but the open, in-pod-facing catalog read (D182). Every
other route listed here requires the bearer token. Note this counts only what *this API declares* —
FastAPI also serves `/openapi.json`, `/docs`, `/docs/oauth2-redirect` and `/redoc` unauthenticated,
which [auth.md](auth.md) covers as part of the exposed open surface. Both redirects and `/catalog`
are covered in [auth.md](auth.md); the redirects also have their own sections below.

## Status codes & the async shape

Provisioning and teardown are asynchronous: `create`/`delete`/`reset` answer a fixed **202 Accepted**
with the env in its pending state and a `Location` header on create; `stop`/`start` answer **200** if
the env is already in the target state, else **202** (idempotent). The terminal outcome arrives as a
surface-② event and is always observable by polling. The one synchronous refusal is the admission
gate (409 — see [admission.md](../lifecycle/admission.md)). Errors are problem+json, and a
problem's `title`/`detail` are **operator-facing copy** — the bot renders them into the chat, so raw
library-exception text never goes there; it goes to the log. Both: [errors.md](errors.md).

## Who may call the boundary (D043/D101/D102)

Surface ① is normally driven by the operator (the bot) with the global operator token, which is
**unrestricted**. As of slice 039 it also admits a per-env **self-action token** — an env-scoped
principal authorized **only** for its own env's whitelisted self-actions (`sync`, `rename`, `read`),
default-deny everywhere else. This is how the worker's short-lived in-pod CLI reaches the controller
for its own
env (D101): the action still goes through this one boundary (reinforcing D043) rather than mutating
cluster state directly, and the long-lived worker *server* still never calls the controller. The
principal resolution + the self-action guard (200/401/403 semantics) are documented in
[auth.md](auth.md).

## The tunnel-open redirect (D089)

`GET /environments/{id}/tunnel/open` is deliberately **unauthenticated** (one of the five this API
declares open — see below): it is a tappable https link the operator opens from Telegram, which
**307-redirects** to
the worker's raw `vscode://` deep link. The controller rewrites the *surfaced* tunnel URL to this
https link at the route layer and in the env projection, but the live tunnel value stays the raw deep
link, so the redirect target is the deep link and never loops back through this route. Every
non-redirect outcome — unknown env, stopped, unreachable, no tunnel — collapses to a **bare 404 with
no body**, so an unauthenticated caller cannot tell those cases apart (no information leak); a genuine
bug still surfaces as a 500. The worker half of D089 (the deep link itself) lives in the worker docs;
the bot half is in [bot Open/Start control](../../../bot/docs/ux/tunnel.md).

## The Headlamp logs redirect (D171)

`GET /logs/{envId}` is the second unauthenticated redirect, and it exists to be **short**. The
operator's Headlamp container-logs deep link is long and unbounded; rendering it into the env-detail
card is what pushes that message past Telegram's 4096-char cap. So the bot links to
`https://kubecoder.home/logs/<envId>` instead and the controller **307-redirects** to the real deep
link, resolved from the optional `headlampLogsUrl` config template by substituting its literal
`{env_id}` token ([config-model.md](../config/config-model.md)). The path deliberately sits at the
root rather than under `/environments/{envId}/…`: it is a redirect *utility* like the probes, not a
REST operation on the resource, and the resource family would cost the characters this exists to
save.

**Both ends of that redirect are built here, and only one of them is surfaced.** `ControllerConfig`
carries a pair of builders whose names say which end is which: `logs_redirect_url(env_id)` is the
**source** — `<externalBaseUrl>/logs/<envId>`, trailing-slash-safe exactly like `tunnel_open_url` —
and `headlamp_logs_link(env_id)` is the **target** the 307 resolves to. The source rides the env
snapshot as `Environment.logsUrl`, set at the single projection seam (`EnvironmentBuilder.build`),
so surface ① reads and surface ② events carry it identically; the target never leaves the process.
That is the same invariant the tunnel link holds, and it is what keeps the unbounded deep link out
of a rendered message.

The link is therefore **derived, not declared**: it is `externalBaseUrl` — already required and
validated — plus a route this codebase owns, so no consumer configures or assembles it and nothing
an operator can set will make a consumer's link and this route disagree. `logsUrl` is null **iff**
`headlampLogsUrl` is unset, which is exactly when the route would 404, so the snapshot never
advertises a dead link; the null rule lives in `logs_redirect_url` rather than at the seam, keeping
"is this redirect usable" in one place. Unlike the tunnel link, it is **not** gated on env status or
on a worker-cache entry — the same reasoning as the route's own no-status-gate rule below. After
this shape landed, `controllerConfig.headlampLogsUrl` is the *only* operator-set value on the whole
path (the bot's former `KUBECODER_HEADLAMP_LOGS_URL` knob is deleted).

**The route performs no env lookup** — that is a design property, not an omission. The target is a
substitution into a fixed, operator-owned string, so there is nothing to resolve: an unknown id
still redirects (Headlamp renders an empty view), and a **stopped or failed** env still redirects,
which is the point — the bot puts this link on the setup-failed block, so logs are exactly what the
operator wants when the env is *not* healthy. Gating it on status would break its main use, and a
lookup would turn an open route into an env-existence oracle (307 = exists, 404 = does not).

Its **one** failure is an unconfigured template ⇒ a **bare 404 with no body**, borrowing
`tunnel/open`'s no-leak form so an open route never emits problem+json — but not its rationale:
there are no failure modes here to conflate. Because the id is never validated, it reaches the
`Location` header as caller input; `RedirectResponse` percent-quotes that value, so a hostile path
segment is encoded rather than splitting the response.

**Surface ① therefore declares five open routes:** `/healthz` and `/readyz` (k8s probes,
machine-called), `tunnel/open` + `/logs/{envId}` (browser-followed redirects), and `/catalog` (the
open in-pod catalog read, D182) — plus the framework's own documentation routes, which
[auth.md](auth.md) accounts for. The two redirects are open for the
same reason: the operator follows them from a Telegram message, in a browser, which carries no
bearer token. `/catalog` is open because an env principal cannot authenticate on a route with no
`{env_id}`, and its payload carries no credential ([auth.md](auth.md)). The controller Service they
sit on is published LAN-only (`isPublic: false`). Neither redirect *target* is controller-owned:
`tunnel/open`'s is the worker's `vscode://` deep link, and `/logs/{envId}`'s is whatever Headlamp the
operator configured.
