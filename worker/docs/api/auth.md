# Surface ③ authentication

Every protected control-API route carries a **per-env bearer token** (D004). The token is minted by
the controller per environment and delivered in the env Secret; the worker only checks it.

`requireToken` (`internal/server/auth.go`) wraps a handler with the check: it extracts the token from
`Authorization: Bearer <token>`, then compares it against the expected token with
`crypto/subtle.ConstantTimeCompare`. A missing or malformed header, a mismatch, **or no token
configured at all** (the `Config.ControlToken` empty-string case) yields `401` problem+json
`unauthenticated`. The constant-time compare avoids leaking the token through timing.

The token is scoped to surface ③ on the control port only. The two localhost listeners
([localhost-subpath.md](localhost-subpath.md), [mcp-server.md](mcp-server.md)) carry **no** token —
their `127.0.0.1` bind excludes off-pod callers instead, while deliberately trusting every co-pod
container ([pod-internal trust model](../../../docs/platform/pod-internal-trust.md)). This is the worker's end of the per-hop
token scheme described in the [wire-surfaces overview](../../../docs/architecture/wire-surfaces.md);
tokens are never shared across hops.
