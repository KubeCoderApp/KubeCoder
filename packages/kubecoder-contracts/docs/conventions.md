# Pydantic conventions

These are the conventions the wire models in `src/kubecoder_contracts/` actually follow.
Every claim below is grounded in a real file. When you add or change a model, follow the
pattern of its module and mirror the change in `../../KubeCoderSpecs/api/*.md` and the
consuming apps (`controller/`, `worker/`, `bot/`).

## The two base classes

Wire models inherit one of two bases — pick by which side of the wire the model lives on.

- **`CamelModel`** (`src/kubecoder_contracts/_base.py`) — the base for every HTTP/event
  surface model. Its `model_config` sets `alias_generator=to_camel`, `populate_by_name=True`,
  and `extra="forbid"`. Fields are declared **snake_case**; they parse from either form and
  serialize **camelCase** (`by_alias`). FastAPI serializes response models `by_alias` by
  default, so the wire stays camelCase. `extra="forbid"` means unknown keys are rejected —
  the contract is closed.
- **`ManifestBase`** (`src/kubecoder_contracts/manifest.py`) — a separate base for the
  repo-owned manifest, because its authoring keys are plain/lowercase YAML, not camelCase.
  It sets only `extra="forbid"` + `populate_by_name=True` and does **not** apply
  `to_camel`; manifest fields are used as-declared, with `alias=` added per field only
  where the YAML key differs (e.g. `code_tunnel` ↔ `codeTunnel`, `auto_start` ↔ `autoStart`).

`Problem` (`src/kubecoder_contracts/problem.py`) is the deliberate exception: it sets
`extra="allow"` (not `forbid`) so RFC 9457 extension members ride along on the error body.

## Field naming and aliasing

- Declare fields **snake_case**; let the base generate the camelCase alias. Do not
  hand-write a camelCase field name.
- Add an explicit `Field(alias=...)` **only** when `to_camel` would produce the wrong wire
  key. The one such case is `Endpoints.load_balancer_ip` in
  `src/kubecoder_contracts/environment.py`, aliased to `loadBalancerIP` (auto-gen would
  yield `loadBalancerIp`).

## Optionality and defaults

- Optional scalars are `X | None = None` (e.g. `Environment.ref`,
  `PodInfo.node_name` in `src/kubecoder_contracts/environment.py`).
- Collections default via `Field(default_factory=list)` / `default_factory=dict`, never a
  mutable literal (e.g. `Environment.services`, `Manifest.secrets`).
- Nested models that should always exist default via `default_factory=<Model>` (e.g.
  `ProfileItem.code_tunnel` in `controller_api.py`, `Manifest.capabilities` /
  `Manifest.preamble` in `manifest.py`).
- A nested model is `X | None = None` only when its absence is meaningful — e.g.
  `Environment.pod` (null while stopped/deleting) and `WorkerEnvConfig.code_tunnel` (null
  when the capability is off), both documented inline at the field.

## Enums

String enums subclass `enum.StrEnum` with explicit lowercase/kebab values, so they
serialize as their string form on the wire. Examples: `EnvStatus`, `PortType`,
`GithubLevel` (`environment.py`); `EventType` (`events.py`, values like
`environment.ready`); `StepStatus`/`TunnelState` (`worker_api.py`); `ProblemType`
(`problem.py`, kebab slugs like `not-found`). Behavior may hang off an enum where it
belongs to the type — see `EnvStatus.counts_against_admission` in `environment.py`.

## Module → surface mapping

The package is the single source of truth for three API surfaces plus two non-HTTP
contracts; each gets its own module (see `src/kubecoder_contracts/__init__.py`):

- **Surface ① controller REST** — `environment.py` (the central `Environment` resource,
  used for reads *and* event payloads) + `controller_api.py` (create request, repo
  discovery, profiles, capacity, generic `ListResponse[T]`).
  Mirrors `../../KubeCoderSpecs/api/controller-api.md`.
- **Surface ② controller events** — `events.py`. `EventEnvelope.data` is the union
  `Environment | EnvironmentDeletedData`; pydantic selects the member by shape (test
  coverage in `tests/test_contracts.py`). Mirrors `controller-events.md`.
- **Surface ③ worker REST** — `worker_api.py` (readyz/status responses).
  Mirrors `worker-api.md`.
- **Session shapes (surface ③ + the surface ① proxy + the persisted registry)** —
  `session.py`: the live `SessionView` / `SessionListResponse` / `SessionOpResult` (served on
  surface ③, proxied per-env on surface ①) and the persisted multi-session `RuntimeState` /
  `SessionEntry` registry (the worker-owned `runtime-state.json` file). It spans more than one
  surface by design, so it is its own module rather than living in `worker_api.py`. Mirrors
  `worker-api.md` (surface ③ + the localhost sub-path) and `controller-api.md` (surface ①).
- **Worker input contract** (non-HTTP) — `worker_input.py`: `WorkerEnvConfig`, the per-env
  ConfigMap the controller authors and the worker reads at startup.
- **Repo-owned manifest** (non-HTTP) — `manifest.py`: parsed `.kubecoder/config.yaml`.
- **Errors (all surfaces)** — `problem.py`: the RFC 9457 problem+json body.

Every model is re-exported from `__init__.py` and listed in `__all__`; add new models to
both, and remove them from both when deleted (no re-exports left at old paths).

## The mirroring rule

This package and `../../KubeCoderSpecs/api/*.md` are one unit of change. A field added,
renamed, retyped, or removed here must be reflected in the matching markdown contract and
in every app that imports the model — in the same change. The model docstrings cite the
relevant spec file and `Dxxx` decisions (e.g. `environment.py` → `controller-api.md`,
D012/D027); keep those citations accurate when you edit.
