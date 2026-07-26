# Surface ③ authentication

Every protected control-API route carries a **per-env bearer token** (D004). The controller mints it
per environment and delivers it in the env Secret as `KUBECODER_CONTROL_TOKEN`; the worker only checks
it. It is **not** the same token as `KUBECODER_ENV_TOKEN`, the self-action token an in-pod client —
the `kc` CLI verbs, the VS Code extension — sends *to* the controller
([../config-input.md](../config-input.md)) — the two are separate credentials in separate directions,
and confusing them is the easy mistake here.

`requireToken` extracts the token from `Authorization: Bearer <token>`, case-insensitively on the
scheme, then compares it with `crypto/subtle.ConstantTimeCompare` so a mismatch cannot be timed. A
missing or malformed header, a mismatch, **or no token configured at all** yields `401` problem+json
`unauthenticated` and the wrapped handler never runs. The no-token-configured case failing closed is
deliberate: a worker that lost its token must reject, not serve.

**The wrap is per route, not mux middleware.** Each protected route is registered wrapped, which means
a newly added surface-③ route is **unauthenticated until its author wraps it**. `/healthz` and
`/readyz` are the two deliberate exceptions, so a kubelet probe needs no credential.

The token is scoped to surface ③ on the control port only. The two localhost listeners
([localhost-subpath.md](localhost-subpath.md), [mcp-server.md](mcp-server.md)) carry **no** token —
their `127.0.0.1` bind excludes off-pod callers instead, while deliberately trusting every co-pod
container ([pod-internal trust model](../../../docs/platform/pod-internal-trust.md)). This is the
worker's end of the per-hop token scheme in the
[wire-surfaces overview](../../../docs/architecture/wire-surfaces.md); tokens are never shared across
hops.
