# The three wire surfaces

KubeCoder is three apps with three wire contracts between them, separated by **direction × trust
boundary** (D007). The contracts themselves are the authoritative, complete description; this doc is
the map that says what each surface is and where to read it — it does not restate them.

| # | Surface | Direction | Producer → Consumer | Contract |
| --- | --- | --- | --- | --- |
| ① | Controller REST API | inbound (north) | bot / mcp-server → controller | [`api/controller-api.md`](../../../KubeCoderSpecs/api/controller-api.md) |
| ② | Controller events | outbound (north) | controller → bot callback sink | [`api/controller-events.md`](../../../KubeCoderSpecs/api/controller-events.md) |
| ③ | Worker REST API | inbound (south) | controller → worker | [`api/worker-api.md`](../../../KubeCoderSpecs/api/worker-api.md) |

There is deliberately **no worker→controller *server* surface** (D002) — the long-lived worker
server never dials the controller. The worker binary's short-lived **in-pod CLI** modes, however, may
call surface ① for their **own** env via a per-env self-action token (D101/D102) — a separate client
process acting as the operator, not the server. See [topology.md](topology.md) for the trust rule
and [controller auth.md](../../controller/docs/architecture/auth.md) for the principal model + guard.

## Why a controller API at all

Not to enable extra frontends: it exists because forcing all orchestration through one clean,
testable API boundary yields a better product (D043). The north **MCP adapter** (D151) — a cheap
second north client of ① (the bot's twin) — is a *consequence* of that boundary, not its
justification. The boundary's depth — how the controller enforces it — lives in the controller scope;
this doc only records the principle.

## Why this seam

Direction × trust is the natural seam. It keeps the bot's two jobs legible (it *calls* ① and
*receives* ②), and it makes the south, low-trust worker visibly distinct from the north bot. The same
seam is what made the **MCP adapter** (D151) cheap to add — it is just another north client of ①.

## What shapes a wire model (D165)

A wire model is designed for **what its consumer needs to see**, and the projection that fills it
adapts the internal sources to that shape — **never the reverse**. A field that exists on a surface
only because some internal producer happens to be shaped that way is a leak, not a contract: it makes
the surface a mirror of one component's mechanics, and it grows a new field every time a new mechanic
appears. The rule binds whoever writes the **projection** as much as whoever writes the model — most
concretely the controller's `Environment` projection, which is where the inversion it names was
found.

Rationale and the worked example that produced it (the environment's `issues` channel, which replaced
three per-mechanism advisory fields):
[`packages/kubecoder-contracts/docs/conventions.md`](../../packages/kubecoder-contracts/docs/conventions.md).

## Shared REST conventions

All three surfaces share one set of conventions, specified once in
[`api/README.md`](../../../KubeCoderSpecs/api/README.md): **no API versioning** (bare paths — a
controller/worker skew is fixed by restarting on the new image, D026; see
[change-discipline.md](../conventions/change-discipline.md)); **RFC 9457 problem+json** errors with
stable `type` slugs; **per-hop bearer tokens** that are never shared across hops; **idempotency keys**
on create; **async 202-then-event** for provision/teardown; and unauthenticated `/healthz` + `/readyz`
on every service. Read `api/README.md` for the detail rather than duplicating it here.

## Beyond the three surfaces

The controller also drives the worker **declaratively**, through a per-env ConfigMap + pod-spec env
(secrets projected by `secretKeyRef` from the ESO catalog, see
[secrets.md](../conventions/secrets.md)) + a per-env Secret holding the control token. This non-HTTP
input contract is documented alongside the worker API. Two further channels are *additions to the
worker surface*, not new top-level surfaces: the localhost-only sub-path the vscode-extension reads
(D071), and the Claude↔worker MCP over localhost (D074); both are covered by the worker contract.
