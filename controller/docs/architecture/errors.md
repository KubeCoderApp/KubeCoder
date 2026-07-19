# Error model

Every non-2xx the controller returns is an RFC 9457 `application/problem+json` body with a stable
`type` slug, matching the other KubeCoder surfaces (the cross-surface contract is in
[`api/README.md`](../../../../KubeCoderSpecs/api/README.md)).

## How it works

Raise `errors.ProblemException(status, ProblemType.<slug>, title, detail=..., extensions=...)`; the
registered `problem_exception_handler` renders the `Problem` body with the `application/problem+json`
content type. Never return ad-hoc error dicts or raise FastAPI's `HTTPException`. Extension members
(e.g. the admission gate's `node`/`runningEnvironments`/`maxEnvironments`) ride along via
`extensions` — `Problem` allows extras.

The `type` slug is never stringly-typed: it comes from `kubecoder_contracts.ProblemType`. The slugs
the controller raises are `unauthenticated` (401), `forbidden`/`namespace_not_whitelisted` (403),
`not_found` (404), `validation_error` (422), `conflict` (409), `admission_blocked` (409),
`name_conflict` (409, rename), `restart_required` (409, sync), `worker_unreachable` (502),
`github_unreachable` (502, repo discovery), and `internal` (500). Pick the existing slug; don't
invent one.

## `title` and `detail` are operator-facing copy

A problem's `title` and `detail` are **written for the operator**, not for whoever reads the pod log:
the bot renders them straight into the chat message — `render.refusal` prints the `title` in bold and
then appends the `detail` as its own line (HTML-escaped, wording unchanged). So a raw library
exception must never be passed into either. A
`detail=str(exc)` on an `httpx` error reflects the env pod's IP, the internal worker URL and an MDN
status link into a Telegram message, which is what slice 085 fixed.

The raw text is still the pod log's only diagnostic for a worker-origin failure, so it is **logged,
not dropped**. The worker-proxy mappings (`sessions.py`, `projects.py`, `tunnel.py`) log the
exception at `warning` and raise a problem carrying operator copy only. Where there is nothing to
tell the operator beyond the `title` — "worker is unreachable", "worker session op failed" — the
problem carries **no `detail`** at all; `render.refusal` appends `detail` only when it is truthy, so
this renders as a clean one-liner.

`str(exc)` is not itself the smell — surfacing a *library* exception is. An internal exception type
whose message is already operator-facing prose is fine to pass through: `repos.py` raises
`GithubUnavailable("all whitelisted namespaces failed to enumerate")` and the `/repos` route puts
that text in the `github-unreachable` problem's `detail`.

## Validate synchronously, record async failures

The mutating operations validate **synchronously** in the request path so the caller gets an
immediate 4xx (`environment_service.create` checks repo format → namespace whitelist → admission, then
schedules the async bring-up). A failure in the **async** half has no pod to read a Failed phase from,
so it is not raised — it is *recorded* on the env's `metadata.json` (status `error`) and surfaced as an
`environment.error` event for the operator to inspect and retry (see
[operations.md](../lifecycle/operations.md), [status-derivation.md](../state/status-derivation.md)).
