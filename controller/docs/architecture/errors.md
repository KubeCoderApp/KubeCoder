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

## Validate synchronously, record async failures

The mutating operations validate **synchronously** in the request path so the caller gets an
immediate 4xx (`environment_service.create` checks repo format → namespace whitelist → admission, then
schedules the async bring-up). A failure in the **async** half has no pod to read a Failed phase from,
so it is not raised — it is *recorded* on the env's `metadata.json` (status `error`) and surfaced as an
`environment.error` event for the operator to inspect and retry (see
[operations.md](../lifecycle/operations.md), [status-derivation.md](../state/status-derivation.md)).
