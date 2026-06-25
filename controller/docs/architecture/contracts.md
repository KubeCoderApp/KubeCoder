# Wire models vs config models

The controller works with two distinct families of Pydantic model, and keeping them apart matters.

## The shared wire models

The request/response and event bodies are **not** defined in the controller — they live in the
`kubecoder-contracts` workspace package and are imported (`from kubecoder_contracts import
Environment, CreateEnvironmentRequest, EventEnvelope, ProblemType, ...`). They derive from
`CamelModel`, so snake_case fields serialise to camelCase JSON automatically and the wire stays
camelCase without per-route effort.

Because these models are shared by the bot and the worker too, **a contract change is a change to the
shared package plus every consumer in the same commit** — the clean-refactor rule
([change-discipline](../../../docs/conventions/change-discipline.md)) applies across app boundaries.
The worker consumes a Go projection of these models, not the Python package; that projection and its
drift gate are documented with the contracts package
([go-codegen.md](../../../packages/kubecoder-contracts/docs/go-codegen.md)).

## The controller's own config models

The controller's configuration is a **separate** family (`config.py`: `ControllerConfig`,
`ProfileConfig`, `ServiceConfig`, …) — camelCase-keyed, `extra="forbid"`, parsed from the
chart-delivered config file, not sent on any wire. They are not wire models and must not be confused
with them; see [config-model.md](../config/config-model.md). The same module also holds the
operational `Settings` read from the pod environment.
