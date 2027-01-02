# The two wire surfaces

KubeCoder has exactly two wire contracts, separated by **direction × trust boundary** (D007). The
contracts in [`api/`](../api/) are the authoritative, complete description of each; this doc
is the map that says what a surface is, who is on each end, and what credential it carries.

| # | Surface | Direction | Producer → Consumer | Contract |
| --- | --- | --- | --- | --- |
| ① | Controller REST API | inbound (north) | bot, mcp-server, the desktop VS Code extension, in-pod clients → controller | [`api/controller-api.md`](../api/controller-api.md) |
| ③ | Worker REST API | inbound (south) | controller → worker daemon | [`api/worker-api.md`](../api/worker-api.md) |

The numbers are stable anchors, so **② is a gap rather than a renumbering**: it named a
controller→bot callback surface, and there is no outbound northward surface any more. Both of the
controller's pushed-state streams are routes on ① that the client dials and holds
([topology.md](topology.md), D225).

Surface ① is called by the operator-level north clients — the bot, the MCP adapter and the desktop
VS Code extension, which runs on the operator's own machine rather than in the cluster — and by
in-pod clients acting for their own environment only (D101), the `kc` CLI and the in-pod VS Code
extension. The worker *daemon* originates no call on any surface — see [topology.md](topology.md)
for that rule and its consequences.

## The credential on each hop

Every hop carries its own bearer, and no token is reused across hops (D004) — nor, on ①, across the
named clients, each of which holds a credential of its own (D224). What each principal means, and how
it is compared, belongs to the scope that enforces it.

| Hop | Credential |
| --- | --- |
| named client → controller (①) | that client's **own** opaque credential — chart-provisioned for the bot and the MCP adapter, minted by the controller for anything else — resolved to a named client principal, unrestricted ([controller auth.md](../../controller/docs/architecture/auth.md)) |
| in-pod client → controller (①) | the per-env **self-action token** ([topology.md](topology.md)) |
| controller → worker daemon (③) | the **per-env control token**, read back from the env Secret per call ([worker auth.md](../../worker/docs/api/auth.md)) |
| MCP client → mcp-server (`/mcp`) | a static inbound bearer, or a JWT from an optional authorization server with the subject allow-listed — one gate decides, never two ([authorization.md](../../mcp-server/docs/authorization.md)). A `fleetAdmin` env pod's Claude is one such client, holding the static bearer ([fleet-admin.md](../platform/fleet-admin.md)) |
| operator → bot | no token — a Telegram user-id allowlist (D040) |
| in-pod caller → worker loopback listeners | none; the `127.0.0.1` bind is the boundary ([pod-internal-trust.md](../platform/pod-internal-trust.md)) |
| in-cluster caller → an env's web editor gate | the env's **editor token**, in `X-Editor-Token` on every request — read off ① by a named client, never by the self-action token ([worker-api.md](../api/worker-api.md#the-editors-gate), [pod-internal-trust.md](../platform/pod-internal-trust.md#the-web-editor)) |
| operator → env pod's sshd | the operator's **own SSH key**, listed deployment-wide in `controllerConfig.sshd.authorizedKeys`; the host authenticates back with a controller-signed host certificate ([ssh-transport.md](../platform/ssh-transport.md)) |

## Why a controller API at all

Not to enable extra frontends: it exists because forcing all orchestration through one clean,
testable API boundary yields a better product (D043). The north MCP adapter (D151) being a cheap
second client of ① is a *consequence* of that boundary, not its justification. How the controller
enforces it is [api-boundary.md](../../controller/docs/architecture/api-boundary.md); this doc records
only the principle.

## Why this seam

Direction × trust is the natural split. It makes the south, low-trust worker visibly distinct from
the north clients, which all speak one surface under one shape of credential. It is also what made
the MCP adapter cheap to add: another north client of ① needed no new surface.

A wire model is designed for **what its consumer needs to see**, never as a mirror of some internal
producer's mechanics (D165); the rule and the worked example that produced it are
[the contracts conventions](../../packages/kubecoder-contracts/docs/conventions.md).

## Shared REST conventions

Both surfaces share one set of conventions, specified once in
[`api/README.md`](../api/README.md): **no API versioning** anywhere — bare paths,
a controller/worker skew fixed by restarting on the new image (D026, see
[change-discipline.md](../conventions/change-discipline.md)); **RFC 9457 problem+json** on every
non-2xx a surface *raises*, with a stable `type` slug (D011) — that contract also lists the known
non-problem answers, which are not defects; **async 202-then-event** for provision and teardown, with
the terminal outcome always observable by polling; and naturally **idempotent** `start`/`stop`/`delete`
(a no-op against the target state is a `200`, not an error).

Every service that serves one of the REST surfaces also exposes unauthenticated `GET /healthz` and
`GET /readyz` for kubelet probes, and so does the MCP adapter, which serves no REST surface at all.
Its gate is not the whole of what it serves either: the two probes and a small set of branding paths
answer without a credential under every gate a deployment can pick, as does the protected-resource
metadata route where an authorization server is configured
([transport.md](../../mcp-server/docs/transport.md)).

## Beyond the two surfaces

The controller also drives the worker **declaratively**, through a per-env ConfigMap plus pod-spec env
(catalog secrets projected by `secretKeyRef`, see [secrets.md](../conventions/secrets.md)) and a
per-env Secret carrying both the surface-③ control token and the surface-① self-action token. That
non-HTTP input contract is documented alongside the worker API. Two things it delivers *over* ③
instead: the env's SSH host key and certificate
([ssh-host-identity.md](../../controller/docs/state/ssh-host-identity.md)), and the certificate for its
HTTPS ports with its key ([https-certificates.md](../../controller/docs/state/https-certificates.md)).
They are secrets that must not ride a ConfigMap and must be re-deliverable without a roll, so the
controller PUTs them.

Three in-pod listeners are **additions to the worker surface**, not new top-level surfaces, and all
are covered by the worker contract: the unauthenticated localhost sub-path on `127.0.0.1:44556` that
the `kc` session CLI, the in-pod VS Code extension and the Claude Code hook scripts the worker
installs all use (D071/D103,
[localhost-subpath.md](../../worker/docs/api/localhost-subpath.md)), the loopback MCP server on
`127.0.0.1:44557` that the in-pod Claude calls (D074,
[worker mcp-server.md](../../worker/docs/api/mcp-server.md)), and the **sshd** on `44522`, which is
the one that is deliberately *not* loopback-bound: the env Service publishes it on port 22 and the
operator reaches it from their workstation, authenticated by key
([ssh-transport.md](../platform/ssh-transport.md)).

The web editor's **gate** on `44558` is the worker's too, and is not surface ③ either: it serves no
route of the worker's, the control token means nothing to it, and it passes a request carrying the
env's editor token to VS Code's own web server unchanged. It listens on the pod IP, which only the
cluster reaches, and its contract is a section of the worker's
([worker-api.md](../api/worker-api.md#the-editors-gate)).

The **HTTPS ports** are the last of the worker's listeners, and serve no route of its own either. Where the
deployment has no HTTPS proxy, the env Service leads each port that asks for HTTPS to one of them, and the
worker passes what comes in on to the program. They answer whoever reaches the env from the network, with no
token, as the program's own port does ([worker-api.md](../api/worker-api.md#the-envs-https-ports)).

The MCP adapter's own north-facing tool surface is **not** one of the `docs/api/*.md` contracts. It
is defined by the code — the tool signatures' type hints *are* its schema — and documented in
[tool-surface.md](../../mcp-server/docs/tool-surface.md).
