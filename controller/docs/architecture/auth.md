# Authentication

KubeCoder authenticates each hop independently with its own bearer token; tokens are never shared
across hops (the system-wide scheme is in [wire-surfaces](../../../docs/architecture/wire-surfaces.md)).
This doc covers the controller's two ends.

## Inbound — surface ① (principal model + self-action guard, D102)

`auth.py` resolves the presented `Authorization: Bearer <token>` to a **principal** and authorizes
per route. Every route carries the guard except the health probes and `tunnel/open`; a missing or
malformed `Authorization` header is a `401 unauthenticated` problem (see [errors.md](errors.md)).

**Operator principal (unchanged).** The bearer equals the global operator token `settings.api_token`
(the ESO-materialised `KUBECODER_API_TOKEN` the bot presents). The compare is **constant-time**
(`secrets.compare_digest`), a controller with **no** token configured rejects everything (no "open
when unset" fallback), and the operator principal is **unrestricted** — it authorizes every route
exactly as the old single-token check did. This path is byte-for-byte preserved; the adversarial
suite locks it down (`test_auth.py`).

**Env-scoped principal.** A per-env **self-action token** `"<env-id>.<secret>"` is minted at every
bring-up and stored under the `{env_id}-control` Secret's `selfActionToken` key — a **distinct**
credential from the per-env control token (the per-hop-token invariant; the control token is
`.`-free and can never authorize surface ①). The guard parses the env-id prefix (split once on `.`),
**validates that prefix against the env-id charset `^[a-z0-9-]+$` BEFORE any cluster read** (so a
forged, syntactically-invalid prefix can never reach `read_namespaced_secret` and surface a non-404
as a 500 — it is rejected `401` first), reads **that** env's Secret with **one** `get_secret` (no
O(envs) scan), and constant-time-compares the **full** presented token against the stored value. The
prefix is only a non-secret lookup key (the env-id is already in the URL/pod/labels); authorization
rests on the full-token match. Any read-back failure fails **closed** to `401`.

**The self-action guard (default-deny).** Authorization is expressed as **data**: a route declares
its self-action (or `None` = operator-only), and `WHITELIST_SELF_ACTIONS` holds the whitelisted set
(`sync` and `rename` — each a single data entry, not a guard rewrite). A
recognized env principal is authorized **only** on a whitelisted self-action **and only** when the
route's `{env_id}` is the principal's own env. Everything else is refused without performing the
action: a non-whitelisted route (incl. the env's own `reset`/`stop`/`start`/`delete` and the
non-env routes) or a cross-env attempt → `403 forbidden`; an absent / unparseable / unknown-env /
non-matching bearer → `401 unauthenticated`. The controller delivers the token to the pod as the
`KUBECODER_ENV_TOKEN` secretKeyRef plus its own in-cluster base URL as the plain
`KUBECODER_CONTROLLER_URL` env var, so the in-pod CLI can call surface ① for its own env.

**Surface ① declares four unauthenticated routes**, each deliberate: `/healthz` and `/readyz` are
Kubernetes probes, while `GET .../tunnel/open` (D089) and `GET /logs/{envId}` (D171) are tappable
operator links — each followed from a Telegram message, in a browser, which carries no bearer. Their
no-leak design (both collapse to a bare, bodyless 404 rather than problem+json) is covered in
[api-boundary.md](api-boundary.md).

Those four are **not the whole unauthenticated surface**, and an audit must not stop there. FastAPI
serves its own documentation routes — `/openapi.json`, `/docs`, `/docs/oauth2-redirect`, `/redoc` —
and the app factory overrides none of them, so they answer without a bearer as well; `/openapi.json`
publishes every documented path, parameter and schema. That is long-standing rather than new, and the
ingress catch-all carries it
([controller-ingress.md](../../../docs/platform/controller-ingress.md)), but it means the LAN-exposed
open surface is **eight** routes: the four this API declares plus the four the framework adds. Both
sets are pinned by `test_unauthenticated_surface_is_exactly_the_known_routes`, which probes every
declared route without a token rather than inspecting its dependencies.

Of the four declared routes, `/logs/{envId}` is the one that takes **arbitrary, unvalidated caller
input**: it performs no env lookup by design, so its `{envId}` is never checked against a real env
and flows into the redirect's `Location` header. Two properties bound it. First, the id is a
**single path segment** — the path param matches no `/`, and an encoded `%2F` fails to match the
route at all (both 404 before the handler runs), so a caller cannot introduce path structure through
it. Second, `RedirectResponse` percent-quotes the `Location` value, so a CR/LF in the segment is
encoded rather than splitting the response. Beyond those, the target's shape is the operator's own
template: the controller substitutes into it and does not otherwise constrain it. Evaluate this
route on those two properties rather than on an env-scoped principal, which it deliberately has none
of — and evaluate the framework's documentation routes separately, on what `/openapi.json`
discloses.

**Why a new token, not the control token.** Reusing `controlToken` on surface ① would put one secret
on two hops in two directions, against the per-hop-token invariant the project treats as load-bearing
(this doc, [wire-surfaces](../../../docs/architecture/wire-surfaces.md)). A distinct token keeps the
hops separate and allows independent scoping/rotation. The k8s-SA-identity alternative (`TokenReview`)
is zero-new-secret but adds a `TokenReview` auth mode + a `create tokenreviews` grant to the
controller — declined to stay with the existing mint-and-read-back machinery. The real security
control is the env-scoped guard regardless of token. This extends D004 (the auth scheme) and is the
in-pod-CLI-may-call-surface-① boundary of D101 (the worker server still never calls the controller —
[topology.md](../../../docs/architecture/topology.md)).

## Outbound — surfaces ② and ③

- **Events (②)** — the emitter sends the callback secret as a bearer to each sink (see
  [events.md](../surfaces/events.md)).
- **Worker (③)** — the controller calls the worker with the **per-env control token** (D004), read
  back from the env's Secret at call time (the controller mints it at bring-up but keeps no copy —
  there is no database). The control API runs on a private in-pod port, never the env's LB IP, so it
  is unreachable from outside the pod network; see [worker-client.md](../surfaces/worker-client.md).
