# Error responses — problem+json

Every non-2xx response on the worker's surfaces is an RFC 9457 `application/problem+json` document
with a stable `type` slug, matching the other KubeCoder surfaces. `internal/problem` is the single
renderer: build a `*problem.Error` with a status, a `contracts.ProblemType` slug, and a title, then
`problem.Write(w, err)` serialises it (a nil detail is omitted). Never write ad-hoc error JSON.

The worker emits exactly five slugs:

| Slug | Status | When |
| --- | --- | --- |
| `unauthenticated` | 401 | missing/invalid/absent control token ([auth.md](auth.md)) |
| `not-found` | 404 | a `{name}` op (clear / status / send / interrupt / log / response) on an unknown session name |
| `capability-unavailable` | 409 | a tunnel route on an env with no tunnel capability |
| `session-busy` | 409 | a headless `send` to a session already busy with an in-flight turn (slice 075) |
| `internal` | 500 | a non-surviving session launch / relaunch, or a failed drive op |

The 404 path uses the unknown-session sentinel — `session.IsUnknownSession` for an interactive name,
`headless.IsUnknownSession` for a headless name — both mapped to `not-found`. `session-busy` is a
**dedicated** type (not `capability-unavailable`) so the controller ① can pass a busy 409 through
distinctly from its own env-not-running 409 (see [surface-3.md](surface-3.md)). A non-error mutation
that targets an already-absent resource is **not** an error — `DELETE /sessions/{name}` returns 204,
not 404.
