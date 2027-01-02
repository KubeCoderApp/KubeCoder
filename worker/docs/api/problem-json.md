# Error responses — problem+json

Every non-2xx the worker **renders itself** is an RFC 9457 `application/problem+json` document with a
stable `type` slug, matching the other KubeCoder surfaces. `internal/problem` is the single renderer:
build an error with a status, a `contracts.ProblemType` slug and a title, then write it. Never write
ad-hoc error JSON — `http.Error` appears nowhere in non-test code.

Two non-2xx paths are **not** problem+json, because the worker never renders them: neither mux installs
a not-found handler, so an unmatched path returns Go's plain-text `404 page not found` and a method
mismatch on a registered pattern returns a plain-text `405`. Callers must treat a non-JSON body on
those two as possible.

`Detail` is never populated by any worker call site — the constructor takes no detail — so a worker
problem document is always `{type, title, status}`.

## The ten slugs

| Slug | Status | When |
| --- | --- | --- |
| `validation-error` | 400 | a headless create whose `env` carries a `KUBECODER_`-prefixed NAME or whose sandbox scope the worker cannot hold, and a headless response stream whose `format` is neither `condensed` nor `raw` |
| `unauthenticated` | 401 | missing, invalid, or no configured control token ([auth.md](auth.md)) |
| `not-found` | 404 | a `{name}` op on an unknown session name, **and** an unknown project verb or component |
| `capability-unavailable` | 409 | a tunnel route on an env with no tunnel capability, an sshd route on an env with no sshd block, the HTTPS certificate's route on an env with no port whose HTTPS the worker ends, the editor-token route while the editor holds no token, or a sandboxed headless create on a pod composed without the sandbox AppArmor profile |
| `session-busy` | 409 | a headless `send` the session refuses: a plain one while a turn is in flight, an opted-in one while that turn is ending or being interrupted |
| `editor-token-refused` | 401 | the editor's gate, on a request without exactly one `X-Editor-Token` equal to the environment's editor token |
| `editor-unreachable` | 502 | the editor's gate, while bound, when the editor's socket does not take its connection |
| `certificate-missing` | 503 | an [HTTPS port](../capabilities/https.md), on a request that comes while the worker holds no certificate |
| `program-unreachable` | 502 | an HTTPS port that no program answers on |
| `internal` | 500 | see below |

The two `editor-` slugs are the editor's gate's, which is not surface ③ but renders through the same
`internal/problem` ([../capabilities/editor.md](../capabilities/editor.md#the-gate)). They are slugs of
their own so a caller tells the gate's refusal and its unreachable answer from anything VS Code
itself sends, which is never problem+json. `certificate-missing` and `program-unreachable` are the HTTPS
ports' in the same way, and go to whoever reaches the env from the network.

The 404 path uses the unknown-session sentinels — one for an interactive name, one for a headless name
— both mapped to `not-found`, plus the project service's unknown-verb and unknown-component sentinels,
which render the sentinel's own message as the title.

`session-busy` is a **dedicated** type rather than `capability-unavailable` so the controller can pass
a busy 409 through distinctly from its own env-not-running 409.

The 500 sources are wider than a session launch: a failed drive op, a failed `POST /env-name` write or
remove, a host-identity `PUT` whose body the sshd capability cannot use (a decode failure and a key or
certificate that does not parse map alike), a certificate `PUT` that the https capability refuses, the
project run route, `POST /local/sessions/{name}/open`, and a response writer that is not an
`http.Flusher` on any of the three SSE handlers.

A mutation targeting an already-absent resource is **not** an error: `DELETE /sessions/{name}` returns
204, never 404.
