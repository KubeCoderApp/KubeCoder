# The three open redirects

Surface ① declares three routes that answer a `307` and carry no auth guard:
`GET /environments/{envId}/tunnel/open` and `GET /environments/{envId}/ssh/open` (both D089), and
`GET /logs/{envId}` (D171). They share a shape —
open, no problem+json, a bare 404 on every failure — for one reason, and they differ in what they
resolve. The rest of the surface is [route-inventory.md](route-inventory.md); the other six open
routes and the framework's own are [auth.md](auth.md).

## Why they carry no bearer

The operator **taps them from a Telegram message**, in a browser. A browser following a link sends
no `Authorization` header and there is nowhere to put one, so a guarded route would be a dead link
for the only caller it has. What bounds the exposure instead is the network: the controller Service
is published LAN-only (`isPublic: false`), and no redirect *target* is a page of the controller's —
`tunnel/open` and `ssh/open` resolve to a `vscode://` deep link, `/logs` to whatever Headlamp the
operator configured. All three also travel through the pod's nginx sidecar, which sets
`proxy_redirect off` so the `Location` header reaches the browser unrewritten
([controller-ingress.md](../../../docs/platform/controller-ingress.md)).

## None may emit problem+json

Every non-redirect outcome collapses to a **bare 404 with no body**. An open route that answered the
controller's error vocabulary would publish it to anyone who probes; a `ProblemException` raised here
would be rendered by its handler and do exactly that. So `tunnel/open` catches `ProblemException`
*specifically* — a genuine bug still surfaces as a 500 — and every route here logs its miss at
`debug`, because a public route collects scanner traffic and an `info` line per hit is noise.
`ssh/open` carries no catch at all: its whole resolution is in-memory lookups, so there is nothing on
its path that can raise one.

The 500 an escaping bug produces is the backstop's ([errors.md](errors.md)): fixed generic prose
under the `internal` slug, naming no environment and nothing route-specific, so it publishes no more
about this env than the status code always did.

That catch is why the tunnel proxy maps **every** worker-origin non-2xx into a problem of its own
([worker-client.md](../surfaces/worker-client.md)): an unmapped one escapes the catch as a 500,
which distinguishes "this env exists and its worker refused" from the 404 an unknown env gets — the
oracle the collapse exists to deny.

## `tunnel/open` — the tappable link (D089)

The route resolves the env's live tunnel status and 307s to the raw `vscode://` deep link the worker
reports. What makes that safe from looping is that the **rewrite lives only at the edges**:
`TunnelService` returns the raw deep link, and the link to this route is substituted in at the route
layer and at the projection seam, so the value this route redirects *to* is always the deep link and
never itself.

Its 404 conflates deliberately. Unknown env, stopped env, unreachable worker, a deployment that
composes no tunnel, and no active tunnel on one that does all produce the same empty 404, so an
unauthenticated caller cannot use the route as an env-existence oracle. The worker half of D089 —
the deep link itself — is in the worker docs; the bot's Open control is
[bot tunnel UX](../../../bot/docs/ux/tunnel.md).

## `ssh/open` — the same shape over the SSH transport (D089)

The second instance of that shape: a 307 to a raw
`vscode://vscode-remote/ssh-remote+ubuntu@<host>/<path>?windowId=_blank` deep link, which is what makes
the bot's **Open** button a plain URL button
([button-rows.md](../../../bot/docs/ux/button-rows.md)).

**The controller builds this deep link, where the tunnel's is the worker's.** `<host>` is what the env
is reached at as the link is followed ([env-exposure.md](../kubernetes/env-exposure.md)), and without
a DNS suffix that is an address the pod may have started without. `<path>` takes a look inside the
pod, so it is the worker's: what its sshd status reports as `opens`
([sshd.md](../../../worker/docs/capabilities/sshd.md#what-a-window-opens)). `ubuntu` is the one login
that sshd accepts.

**It reads the caches directly, not a service and not the projection.** There is no sshd service to
proxy, and the projected `capabilities.sshd.url` *is* this route — so resolving through either would
loop (the same no-loop rule the tunnel's rewrite obeys). `EnvironmentBuilder.ssh_deep_link` is the
whole gate, and the projection's `url` is present by the same answer, so the card offers no link that
this route refuses. An unknown, stopped or unreachable env has no worker status, a deployment with the
transport disabled and an sshd that is down report no `opens`, and an env that is reached at nothing
has no host: all of them collapse to the same bare 404.

## `/logs/{envId}` — the short Headlamp link (D171)

A Headlamp container-logs deep link is long and unbounded, and rendering one into the env-detail
card is what pushes that message past Telegram's 4096-character cap. So consumers link to
`/logs/<envId>` under [KubeCoder's own address](own-address.md) and the controller 307s to the real
link, resolved by substituting the literal `{env_id}` token in the operator's `headlampLogsUrl`
template ([config-model.md](../config/config-model.md)).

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

[`OwnAddress`](own-address.md) mints the **source** end of all three links — `tunnel_open_url`,
`ssh_open_url` and `logs_redirect_url`, each this codebase's own route under KubeCoder's own address
— and each is `None` while KubeCoder has none. The logs link's **target**, the one the 307 resolves
to, is `ControllerConfig.headlamp_logs_link`. Its source rides the environment snapshot as the
top-level `Environment.logsUrl` — not a `capabilities` member, since it is an address the controller
mints about the env and no state of a feature — set at the single projection seam, so a read and a
pushed state frame carry it identically; the target never leaves the process. That is what keeps the
unbounded deep link out of a rendered message, and it is the same invariant the tunnel link holds.

So the link is **derived, not declared**: no consumer configures or assembles it, and nothing an
operator can set will make a consumer's link and this route disagree.

`logsUrl` is null **iff** `headlampLogsUrl` is unset, which is exactly when the route would 404, or
KubeCoder has no address, so the snapshot never advertises a dead link. Both rules live in
`logs_redirect_url` rather than at the projection seam, keeping "is this redirect usable" in one
place. Unlike the tunnel link, `logsUrl` is **not** gated on env status or on a worker-cache entry —
the same reasoning as the route's own no-status-gate rule.
