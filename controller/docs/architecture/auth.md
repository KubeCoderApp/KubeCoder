# Authentication

Who the controller lets in on surface ① and what it presents on its way out. Inbound is a
**principal model** (D102): a bearer resolves to a principal, and each route declares what that
principal must be. KubeCoder authenticates each hop with its own token and never shares one across
hops (D004; the system-wide scheme is
[wire-surfaces](../../../docs/architecture/wire-surfaces.md)). Which routes carry which guard is a
column in [route-inventory.md](route-inventory.md).

## Inbound — resolving a principal (D102)

`auth.py` reads the `Authorization: Bearer <token>` header and resolves it, in order:

**The client principal.** The bearer is the credential of one of the **named clients**, each holding
its own (D224). The set has two halves and both resolve: the chart-provisioned `ClientRegistry`
([settings.md](../config/settings.md)) and the durable store of credentials the controller minted
itself ([client-credentials.md](client-credentials.md)). Either half holds one record per client —
that client's **name** beside the credential's SHA-256 digest, never the credential itself.
Resolution digests the presented bearer once and `secrets.compare_digest`s it against **every**
stored digest, in both halves, with no early break anywhere — so the time taken narrows down neither
which client matched nor which half it was in. A controller with **no** client registered over an
empty store rejects every client bearer — there is no "open when unset" fallback, because a
config-delivery failure would otherwise silently publish the whole orchestration surface. A client
principal is **unrestricted**: it authorizes every guarded route.

**The env-scoped principal.** A per-env **self-action token** `"<env-id>.<secret>"` is minted on
first create, **reused** across later bring-ups rather than rotated (D128), and stored under the
`{env_id}-control` Secret's `selfActionToken` key. Resolution is: split once on `.` to recover the
env-id prefix; **validate that prefix against the env-id
charset `[a-z0-9-]+` before any cluster read**; read *that* env's Secret with one `get_secret` (no
O(envs) scan); constant-time-compare the **full** presented token against the stored value. The
prefix is only a non-secret lookup key — the env-id is already in the URL, the pod and the labels —
so authorization rests entirely on the full-token match. Any read-back failure fails **closed** to
`401`.

The charset check exists to keep attacker-controlled text out of the Kubernetes client: a
syntactically invalid prefix that reached `read_namespaced_secret` could surface a non-404 as a
`500`. It is matched with `fullmatch`, not a `$` anchor, because `$` matches before a trailing
newline and a `"envabc\n"` prefix would otherwise slip through the primary guard.

Client resolution runs first, so a client credential never reaches this parse whatever it happens to
contain. A token with no `.` in it never parses as an env principal either, which is what keeps the
per-env control token — `.`-free by construction — from ever resolving to one.

## Why each client holds its own credential (D224)

A credential is **fully opaque**: a bare random string with no structure, and nothing parses one. The
client's identity is not in it — the name lives in the record beside the digest — so
replacing a credential swaps the secret and leaves the name, and durable per-client state keyed by
that name survives the replacement. The one such state today is the fleet stream's notification
cursor ([fleet-stream.md](../surfaces/fleet-stream.md)). A parseable credential would invite logic
built on its shape; a name in the record costs nothing and avoids that.

The stored form is a **hash, not a ciphertext**: one-way, so there is no key to manage and nothing to
rotate, at the cost that a credential is readable only at the moment it is created.

Naming the clients buys **identity, not scoping**. Every named client authorizes every guarded
route; per-client least privilege is a separate change with its own driver.

Which clients exist is never a list here. The **static** half is a fact about the deployed chart —
one variable per client on the controller's Deployment, each from a Secret of its own
([secrets.md](../../../docs/conventions/secrets.md)). Such a credential is revoked by putting another
value in its Secret, or by taking the variable away, and then restarting the controller, which reads
them only as it starts. It is not surgical, because that roll cuts every other client off for its
length. The **minted** half is a
record in the controller's own store, revoked by one route call and effective on the next request —
[client-credentials.md](client-credentials.md) carries both, and
[client-enrollment.md](client-enrollment.md) carries how a machine holding no credential obtains its
first.

## Both principals reach the handler

The guard is a route-level dependency and also a source of information: it puts the principal it
resolved on `request.state.principal`, and `current_principal(request)` reads it back — bare from a
handler that takes a `Request`, or as `Annotated[Principal, Depends(current_principal)]`. FastAPI
solves route-level dependencies before an endpoint's own parameter dependencies, so the attribute is
set by the time a handler looks. `Principal` is `ClientPrincipal(name) | EnvPrincipal(env_id)`; a
handler that wants only the former narrows with `isinstance`. This is what lets per-caller state be
keyed by the client that made the call.

## The self-action guard is default-deny

Authorization is expressed as **data**. A route declares its self-action, or `None` for
operator-only, and `WHITELIST_SELF_ACTIONS` holds the permitted set — **the in-pod verb set**:
`restart`, `stop`, `rename`, `read`, `timers`, `check`. A recognized env principal is authorized **only** on a
whitelisted self-action **and only** when the route's `{env_id}` matches the principal's own env.
Everything else is refused before the action runs:

- a non-whitelisted route — including the env's own `reset`/`start`/`kill`/`delete`, and every route
  with no `{env_id}` at all — or a cross-env attempt → **`403 forbidden`**;
- an absent, unparseable, unknown-env or non-matching bearer → **`401 unauthenticated`**.

**What the set is scoped by** (D101/D102): a verb belongs on it when a dev inside the pod needs it to
work on their own environment without leaving it. `restart` is the one that applies a config fix
([restart.md](../lifecycle/restart.md)); `stop` lets a dev shut their env down from inside it.
`reset` is deliberately **not** a member, and its absence is not an oversight to be corrected later:
it refuses any env that is not `stopped`, and a stopped env has no pod to call from, so an in-pod
`reset` would refuse every invocation it could ever make.

Adding a self-action is one whitelist entry plus one route declaration, never a guard rewrite. That
is how `read` (D184) arrived: it lets an env principal self-read `GET /environments/{env_id}` for
its own env, so an in-pod client (`kc status` / `kc env describe`) reads this env's snapshot using
the same token it restarts with. The route already carries `{env_id}`, so the existing own-env check
governs it unchanged and the `Environment` response shape is untouched. The
[pushed env-state stream](../surfaces/env-state-stream.md) rides that same entry rather than adding
one: it serves the same resource, and a second self-action would be a second name for one
capability. `timers` is one entry for the three env-scoped timer routes. They carry `{env_id}`, so
the own-env check governs them, and they then serve only the project that env's record names. So an
in-pod caller never names a repository and cannot reach another project's timers
([store.md](../timers/store.md)).

`check` (D302) is the manifest check, `POST /environments/{env_id}/manifest-check`: restart's
composition step run on a manifest the caller sends, which changes nothing
([restart.md](../lifecycle/restart.md#step-2-on-its-own-the-manifest-check-d302)). It is on the set
for the reason `restart` is — a dev checks a configuration from inside the pod before restarting on
it — and it is a self-action rather than an open route beside `/catalog` because what it answers is
more than the catalog shows: a capability grant the deployment does not declare is refused with the
grant names the deployment *does* declare, which `/catalog` leaves out. Every caller runs inside an
environment, so the token costs it nothing. The route carries `{env_id}`, so the own-env check
governs it, and the env it names is only the one the candidate is composed as.

The controller delivers the token to the pod as the `KUBECODER_ENV_TOKEN` secretKeyRef and its own
in-cluster origin as the plain `KUBECODER_CONTROLLER_URL` env var — those two plus the env-id the pod
already carries are what an in-pod client needs to call surface ① for its own environment.

**Why a distinct token rather than the control token.** Reusing `controlToken` on surface ① would
put one secret on two hops in two directions, against the per-hop invariant the project treats as
load-bearing. A separate token keeps the hops independently scopable and rotatable. The
zero-new-secret alternative — k8s SA identity via `TokenReview` — would add a `TokenReview` auth mode
and a `create tokenreviews` grant to the controller, so the existing mint-and-read-back machinery
wins. The real security control is the env-scoped guard, whichever token carries it.

## The open surface is larger than the routes this API declares

Ten declared routes carry no guard, each deliberately: `/healthz` and `/readyz` are machine-called
Kubernetes probes; `GET .../tunnel/open`, `GET .../ssh/open` (both D089) and `GET /logs/{envId}`
(D171) are browser-followed operator links ([redirect-routes.md](redirect-routes.md)); `GET
/catalog` (D182) is the in-pod-facing catalog read; `GET /address` is asked by the `manual`
container of the controller's own pod, which holds no credential, and tells a caller only what it
has reached already ([own-address.md](own-address.md)); `GET /ca.crt` is fetched in a browser by whoever
installs KubeCoder's root, and a certificate is no secret
([certificate-authority.md](../state/certificate-authority.md)); and `POST /clients/enrollments` with `GET
/clients/enrollments/{requestId}` are the pair a machine holding no credential has no bearer to call
anything else with ([client-enrollment.md](client-enrollment.md)) — neither of which mints, since
the approval that does is guarded.

**Why `/catalog` is open.** An env principal *cannot* authenticate on it — the route has no
`{env_id}` path param, so the guard resolves no route env and would `403` every env principal — and
both fixes (env-scoping the URL, or a global-read allowlist) cost more than the route is worth. The
payload carries names, one-line descriptions, ports, the memory ceiling each entry's sidecar runs
under, whether a service mounts `/work`, and the home paths a toolchain provides: **no credential**. What the route excludes is credentials and internal layout (images, container env, the
persistence subfolder), which is why a ceiling, a list of home paths and a service's `/work` flag
join it without reopening the question. The secret *names* it
lists are the catalog Secret's keys (keys-only, D031), already LAN-visible under the same names;
beside them it maps each secret the deployment hands every environment to the variables it arrives
as (D275) — names again, and the ones an author needs to avoid declaring that secret a second time.
Being open, it also accepts one keys-only cluster read per anonymous request, and degrades a catalog
it cannot use — unreadable, or read fine but missing a key the deployment declares for itself
([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)) — to an empty `secrets` list
and an empty deployment-wide map, never a partial one, while still answering `200`: `/catalog`
never returns an error status. The
principal model and the whitelist are untouched by it.

Those ten are **not the whole unauthenticated surface**, and an audit must not stop there. FastAPI
serves `/openapi.json`, `/docs`, `/docs/oauth2-redirect` and `/redoc`, and the app factory overrides
none of them, so the LAN-exposed open surface is **fourteen** routes: the ten this API declares plus
the four the framework adds, of which `/openapi.json` publishes every documented path, parameter and
schema. The ingress catch-all carries them
([controller-ingress.md](../../../docs/platform/controller-ingress.md)). Both sets are pinned by
`test_unauthenticated_surface_is_exactly_the_known_routes`, which probes every declared route
without a token rather than inspecting its dependencies.

Of the ten, `/logs/{envId}` is the one that reflects unvalidated caller input into a response
header; evaluate it on the two properties that bound its `Location` rather than on a principal it
deliberately has none of ([redirect-routes.md](redirect-routes.md)). The enrollment pair takes
caller input too, and both of its inputs are bounded before they reach anything: the requested name
by the shared wire rule, the request id by being nothing but a lookup key in an in-memory map.
Evaluate the framework's documentation routes separately, on what `/openapi.json` discloses.

## Outbound — surface ③

The controller opens no connection to a north client, so it presents a credential in one direction
only.

- **Worker (③)** — the controller presents the **per-env control token** (D004), read back from the
  env's Secret at call time: the controller mints it at bring-up and keeps no copy, because there is
  no database. The worker's control API listens on a private in-pod port, never the env's
  load-balancer IP, so it is unreachable from outside the pod network
  ([worker-client.md](../surfaces/worker-client.md)).
