# The three open redirects

Surface ① declares three routes that answer a `307` and carry no auth guard:
`GET /environments/{envId}/tunnel/open` and `GET /environments/{envId}/ssh/open` (both D089), and
`GET /logs/{envId}` (D171). They share a shape —
open, no problem+json, a bare 404 on every failure — for one reason, and they differ in what they
resolve. The rest of the surface is [route-inventory.md](route-inventory.md); the other three open
routes and the framework's own are [auth.md](auth.md).

## Why they carry no bearer

The operator **taps them from a Telegram message**, in a browser. A browser following a link sends
no `Authorization` header and there is nowhere to put one, so a guarded route would be a dead link
for the only caller it has. What bounds the exposure instead is the network: the controller Service
is published LAN-only (`isPublic: false`), and no redirect *target* is controller-owned —
`tunnel/open` and `ssh/open` resolve to the worker's own deep links, `/logs` to whatever Headlamp
the operator configured. All three also travel through the pod's nginx sidecar, which sets
`proxy_redirect off` so the `Location` header reaches the browser unrewritten
([controller-ingress.md](../../../docs/platform/controller-ingress.md)).

## None may emit problem+json

Every non-redirect outcome collapses to a **bare 404 with no body**. An open route that answered the
controller's error vocabulary would publish it to anyone who probes; a `ProblemException` raised here
would be rendered by its handler and do exactly that. So `tunnel/open` catches `ProblemException`
*specifically* — a genuine bug still surfaces as a 500 — and every route here logs its miss at
`debug`, because a public route collects scanner traffic and an `info` line per hit is noise.
`ssh/open` carries no catch at all: its whole resolution is an in-memory dict lookup, so there is
nothing on its path that can raise one.

The 500 an escaping bug produces is the backstop's ([errors.md](errors.md)): fixed generic prose
under the `internal` slug, naming no environment and nothing route-specific, so it publishes no more
about this env than the status code always did.

That catch is why the tunnel proxy maps **every** worker-origin non-2xx into a problem of its own
([worker-client.md](../surfaces/worker-client.md)): an unmapped one escapes the catch as a 500,
which distinguishes "this env exists and its worker refused" from the 404 an unknown env gets — the
oracle the collapse exists to deny.

## `tunnel/open` — the tappable https link (D089)

The route resolves the env's live tunnel status and 307s to the raw `vscode://` deep link the worker
reports. What makes that safe from looping is that the **rewrite lives only at the edges**:
`TunnelService` returns the raw deep link, and the https link is substituted in at the route layer
and at the projection seam, so the value this route redirects *to* is always the deep link and never
itself.

Its 404 conflates deliberately. Unknown env, stopped env, unreachable worker, a deployment that
composes no tunnel, and no active tunnel on one that does all produce the same empty 404, so an
unauthenticated caller cannot use the route as an env-existence oracle. The worker half of D089 —
the deep link itself — is in the worker docs; the bot's Open control is
[bot tunnel UX](../../../bot/docs/ux/tunnel.md).

## `ssh/open` — the same shape over the SSH transport (D089)

The second instance of that shape: a 307 to the worker's raw
`vscode://vscode-remote/ssh-remote+ubuntu@<host>/…` deep link, which is what makes the bot's **Open**
button a plain URL button ([button-rows.md](../../../bot/docs/ux/button-rows.md)).

**It reads the worker-status cache directly, not a service and not the projection.** There is no
sshd service to proxy, and the projected `capabilities.sshd.url` *is* this route — so resolving
through either would loop (the same no-loop rule the tunnel's rewrite obeys). The cache entry is the
whole gate, and it exists only for a running-and-reachable env: an unknown, stopped or unreachable
env, a deployment with the transport disabled, and an sshd that is down all collapse to the same
bare 404.

Nothing on that path can raise a `ProblemException` — the read is an in-memory dict lookup — so
unlike `tunnel/open` the route carries no catch.

## `/logs/{envId}` — the short Headlamp link (D171)

A Headlamp container-logs deep link is long and unbounded, and rendering one into the env-detail
card is what pushes that message past Telegram's 4096-character cap. So consumers link to
`<externalBaseUrl>/logs/<envId>` and the controller 307s to the real link, resolved by substituting
the literal `{env_id}` token in the operator's `headlampLogsUrl` template
([config-model.md](../config/config-model.md)).

**The path sits at the root, not under `/environments/{envId}/…`.** It is a redirect utility like
the probes rather than a REST operation on the resource, and the resource family would cost the very
characters the route exists to save.

**The route performs no env lookup** — a design property, not an omission. The target is a pure
substitution into a fixed, operator-owned string, so there is nothing to resolve. An unknown id
still redirects (Headlamp renders an empty view, a perfectly good answer), and a stopped or failed
env still redirects — which is the point, since the bot renders this link on the setup-failed block
and logs are exactly what the operator wants when the environment is *not* healthy. Gating on status
would break the main use, and a lookup would turn an open route into an env-existence oracle
(`307` = exists, `404` = does not).

Its **one** failure is an unconfigured template, which is the bare 404. Unlike `tunnel/open`'s, that
404 conflates nothing — the route has no other failure mode.

Because the id is never validated it reaches the `Location` header as caller input. Two properties
bound that: the path param matches a **single segment** (an encoded `%2F` fails to match the route
at all, so a caller cannot introduce path structure), and `RedirectResponse` percent-quotes the
`Location` value, so a CR/LF is encoded rather than splitting the response.

## The link is derived, and only the source end is surfaced

`ControllerConfig` mints all three links and its method names say which end is which —
`tunnel_open_url` and `ssh_open_url` are sources whose target is the worker's own deep link, so the
controller mints one end only. The logs pair has both: `logs_redirect_url` is
the **source** — `<externalBaseUrl>/logs/<envId>`, trailing-slash-safe exactly like its two
siblings — and `headlamp_logs_link` is the **target** the 307 resolves to. The source rides
the environment snapshot as the top-level `Environment.logsUrl`, set at the single projection seam,
so a surface-① read and a surface-② event carry it identically; the target never leaves the process.
That is what keeps the unbounded deep link out of a rendered message, and it is the same invariant
the tunnel link holds.

So the link is **derived, not declared**: it is `externalBaseUrl` — already required and validated —
plus a route this codebase owns, which means no consumer configures or assembles it and nothing an
operator can set will make a consumer's link and this route disagree. `controllerConfig.headlampLogsUrl`
is the only operator-set value on the whole path.

`logsUrl` is null **iff** `headlampLogsUrl` is unset, which is exactly when the route would 404, so
the snapshot never advertises a dead link. That rule lives in `logs_redirect_url` rather than at the
projection seam, keeping "is this redirect usable" in one place. Unlike the tunnel link, `logsUrl`
is **not** gated on env status or on a worker-cache entry — the same reasoning as the route's own
no-status-gate rule.
