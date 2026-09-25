# Error responses — problem+json

Every non-2xx the worker **renders itself** is an RFC 9457 `application/problem+json` document with a
stable `type` slug, matching the other KubeCoder surfaces. `internal/problem` is the single renderer:
build an error with a status, a `contracts.ProblemType` slug and a title, then write it. Never write
ad-hoc error JSON — `http.Error` appears nowhere in non-test code.

Two non-2xx paths are **not** problem+json, because the worker never renders them: neither mux installs
a not-found handler, so an unmatched path returns Go's plain-text `404 page not found` and a method
mismatch on a registered pattern returns a plain-text `405`. Callers must treat a non-JSON body on
those two as possible.

The constructor takes no detail, so a worker problem document is `{type, title, status}` — except
`session-unavailable`, whose route sets `Detail` to the cause the delivery met
([../sessions/inbox-delivery.md](../sessions/inbox-delivery.md)).

## The seven slugs

| Slug | Status | When |
| --- | --- | --- |
| `unauthenticated` | 401 | missing, invalid, or no configured control token ([auth.md](auth.md)) |
| `not-found` | 404 | a `{name}` op on an unknown session name, **and** an unknown project verb or component |
| `capability-unavailable` | 409 | a tunnel route on an env with no tunnel capability, or an sshd route on an env with no sshd block |
| `session-busy` | 409 | a headless `send` to a session already busy with an in-flight turn |
| `conflict` | 409 | an inbox message addressed to a headless session, which has no inbox |
| `session-unavailable` | 503 | an inbox message to an interactive session that cannot take one now — retryable, unlike `not-found` |
| `internal` | 500 | see below |

The 404 path uses the unknown-session sentinels — one for an interactive name, one for a headless name
— both mapped to `not-found`, plus the project service's unknown-verb and unknown-component sentinels,
which render the sentinel's own message as the title.

`session-busy` is a **dedicated** type rather than `capability-unavailable` so the controller can pass
a busy 409 through distinctly from its own env-not-running 409.

The 500 sources are wider than a session launch: a failed drive op, a failed `POST /env-name` write or
remove, a host-identity `PUT` whose body the sshd capability cannot use (a decode failure and a
key or certificate that does not parse map alike), the project list and run routes,
`POST /local/sessions/{name}/open`, and a response writer that
is not an `http.Flusher` on any of the three SSE handlers.

A mutation targeting an already-absent resource is **not** an error: `DELETE /sessions/{name}` returns
204, never 404.
