# Pydantic conventions

These are the conventions the wire models in `src/kubecoder_contracts/` actually follow.
Every claim below is grounded in a real module. When you add or change a model, follow the
pattern of its module and mirror the change in `../../KubeCoderSpecs/api/*.md` and the
consuming apps (`controller/`, `bot/`, `mcp-server/` — the Python importers; the Go
`worker/` consumes the generated projection instead, see [go-codegen.md](go-codegen.md)) in
the same change, their test fixtures included.

## The two base classes

Wire models inherit one of two bases — pick by which side of the wire the model lives on.

- **`CamelModel`** (`_base.py`) — the base for every HTTP/event surface model. Its
  `model_config` sets `alias_generator=to_camel`, `populate_by_name=True`, and
  `extra="forbid"`. Fields are declared **snake_case**; they parse from either form and
  serialize **camelCase** (`by_alias`). FastAPI serializes response models `by_alias` by
  default, so the wire stays camelCase. `extra="forbid"` means unknown keys are rejected —
  the contract is closed.
- **`ManifestBase`** (`manifest.py`) — a separate base for the repo-owned manifest, because
  its authoring keys are plain/lowercase YAML, not camelCase. It sets `extra="forbid"` +
  `populate_by_name=True` and does **not** apply `to_camel`; manifest fields are used
  as-declared, with an explicit `alias=` added per field only where the YAML key differs
  (e.g. `code_tunnel` ↔ `codeTunnel`, `auto_start` ↔ `autoStart`, `ssl_offload` ↔
  `sslOffload`, `working_dir` ↔ `workingDir`).

`Problem` (`problem.py`) is the deliberate exception: it sets `extra="allow"` (not `forbid`)
so RFC 9457 extension members ride along on the error body.

Models are **not frozen** — they are mutable by design (the controller builds an
`Environment` up incrementally as it reconstitutes it), and the tests mutate instances.

## Field naming and aliasing

- Declare fields **snake_case**; let the base generate the camelCase alias. Do not
  hand-write a camelCase field name.
- Add an explicit `Field(alias=...)` on a `CamelModel` **only** when `to_camel` would
  produce the wrong wire key. The one such case is `Endpoints.load_balancer_ip`
  (`environment.py`), aliased to `loadBalancerIP` (auto-gen would yield `loadBalancerIp`).

## Optionality and defaults

- Optional scalars are `X | None = None` (e.g. `Environment.ref`, `PodInfo.node_name`).
- Collections default via `Field(default_factory=list)` / `default_factory=dict`, never a
  mutable literal (e.g. `Environment.services`, `Environment.issues`, `Manifest.secrets`).
- Nested models that should always exist default via `default_factory=<Model>` (e.g.
  `ProfileItem.code_tunnel` in `controller_api.py`, `Manifest.capabilities` /
  `Manifest.preamble`).
- A nested model is `X | None = None` only when its absence is meaningful — e.g.
  `Environment.pod` (null while stopped/deleting) and `WorkerEnvConfig.code_tunnel` (null
  when the capability is off), documented inline at the field.
- A `bool | None` field is a deliberate **tri-state** where the third state is load-bearing
  — the manifest's per-cluster write grants (`kube_dev_write` / `kube_prd_write`) use it so
  "unset" can resolve to a global default rather than `False`.

## Enums

String enums subclass `enum.StrEnum`, so they serialize as their string form on the wire.
The rule is: the **member name is a clean Python identifier; the `.value` is the verbatim
wire slug**, which may contain characters an identifier can't — e.g.
`PortType.tcp_udp = "tcp/udp"` and `TunnelState.login_required = "login_required"`. Most
slugs are lowercase/kebab (`ProblemType` like `not-found`, `EventType` like
`environment.ready`). Behavior may hang off an enum where it belongs to the type — see
`EnvStatus.counts_against_admission` (`environment.py`).

The env **port type** is a closed L4 set — `http | https | tcp | udp | tcp/udp` (`PortType`,
`environment.py`); a catch-all `other` was removed so an exposed port is always classifiable
(D084).

## Serialization — present-but-null

Optional fields serialize as **present `null` keys, never dropped** — the package does not
use `exclude_none`. A surface-② event payload and a surface-① list result therefore have the
**identical shape** for the same model, which is what lets the bot reconcile from either a
live event or a `GET /environments` snapshot uniformly (D083). This is enforced by tests
(`test_event_environment_serialises_present_but_null`).

## The wire model leads; the projection adapts (D165)

A wire model is designed for **what the operator needs to see**, and the projection that fills
it adapts the internal sources to that shape — **never the reverse**. A field that exists on the
wire only because some internal producer happens to be shaped that way is a **leak, not a
contract**: it turns the API into a mirror of the controller's mechanics, and it grows a new
field every time a new mechanic appears.

`Environment`'s advisory surface is the worked example that produced the rule. It accumulated one
field per detection mechanism, so its shape was driven by its data sources — exactly the inversion
named above. The correction is **one generic channel** that a new problem source *files onto*
rather than growing a fourth field beside; the per-mechanism fields it absorbs are retired with
their last producer.

- **`Environment.issues: list[EnvIssue]`** is that channel. It is **always present** and `[]` when
  there is nothing to report — never null, never absent — so a consumer renders it unconditionally
  instead of branching on absence.
- **`IssueSeverity` has exactly two members.** `error` means *the environment can't start*;
  `warning` is everything else. That demarcation is the *definition* of the members, which is why
  it lives on the enum rather than in prose elsewhere. There is deliberately **no `info`**: a level
  nobody acts on gets ignored, and an ignored level is worse than an absent one.
- **An entry is pure prose** — `severity`, `title`, optional `detail`, optional `time`. There is no
  `kind`, no id and no machine-readable discriminator, so a consumer cannot branch on issue
  identity and producers own their own wording. `time` is optional because an entry re-derived on
  every read has no meaningful timestamp; `detail` is optional because a title-only entry is valid.
- **Entries carry no action and no action payload.** Where an operator action exists, a separate
  field carries it — `Environment.cleanup_pending` — and the entry's prose is what points the
  operator at the function.
- **`EnvIssue` is not wire-only.** It is designed for two homes: this wire field and the
  controller's persisted issue list. It must round-trip through plain JSON persistence as
  faithfully as through the API, which is why it stays a plain `CamelModel` with no wire-side-only
  behaviour hung off it.
- **`SetupStatus` is deliberately not folded in.** It carries per-step command output and is
  rendered differently; a generic prose channel would not serve it.

## A rule more than one layer must agree on is exported, not copied

Most validation here is a `@model_validator` on the model it guards, and stays private. A rule that
a **consuming app** must apply to its own surface is different: it is exported as a public name from
`__init__.py` like any model, so there is one definition rather than a copy per consumer.

`is_platform_env_name` (`manifest.py`, with `PLATFORM_ENV_NAMES` + `PLATFORM_ENV_PREFIX`) is the
case in point — which env-var names the platform owns and an author therefore may not declare. The
manifest `env` validator applies it here; wherever the controller needs the same rule — the
profile-level `env` it reads from its own config, and telling a merged user env apart from the
platform env — it **must** import this predicate rather than restate the set. A second hardcoded
list in any consumer is a drift bug waiting to happen.

Two properties make the rule durable, and both are deliberate:

- The `KUBECODER_` half is a **prefix predicate, not an enumeration** of today's members. D106 makes
  the prefix the rule, so a variable minted later is reserved with no edit here.
- The unprefixed half **must** be an explicit set, because those names are third-party (named by the
  tool that reads them, per D106's exemption) and cannot be derived. Its authority is the
  controller's `PodComposer._dev_env`. Contracts is the lower layer and cannot import the
  controller, so that tie cannot hold by construction — a **controller-side test** is what enforces
  it, and it is required rather than optional.

`is_valid_env_var_name` (same module) is the second predicate under this rule: the POSIX name-shape
check is applied to the manifest level by `Manifest._validate_env` and to the profile level by the
controller's startup guard, from one definition rather than a copy of the pattern in each caller.

## Module → surface mapping

The package is the single source of truth for the three API surfaces plus several non-HTTP
contracts; each gets its own module (see `__init__.py`):

- **Surface ① controller REST** — `environment.py` (the central `Environment` resource, used
  for reads *and* event payloads) + `controller_api.py` (create request, repo discovery,
  profiles, capacity, generic `ListResponse[T]`) + `sync.py` (the env-sync request/result).
  Mirrors `controller-api.md`.
- **Surface ② controller events** — `events.py`. `EventEnvelope.data` is the three-member
  union `Environment | EnvironmentDeletedData | AgentNotificationData`; pydantic selects the
  member by shape (covered in `tests/test_contracts.py`). Mirrors `controller-events.md`.
- **Surface ③ worker REST** — `worker_api.py` (readyz/status + tunnel/capability responses).
  Mirrors `worker-api.md`.
- **Session shapes (surface ③ + the surface ① proxy + the persisted registry)** —
  `session.py`: the live `SessionView` / `SessionListResponse` / `SessionOpResult` and the
  persisted `RuntimeState` / `SessionEntry` registry (the worker-owned `runtime-state.json`).
  It spans more than one surface by design, so it is its own module.
- **Worker→controller SSE forward** — `notifications.py`: the notification payloads the
  worker streams and the controller subscribes to. Modelled **flat** (not a discriminated
  union) so it projects cleanly to Go and stays inside the worker codegen closure (see
  [go-codegen.md](go-codegen.md)).
- **Setup status (surfaces ①/②/③ + a persisted file)** — `setup_status.py`: the advisory
  setup progress/result shapes the worker publishes and the controller renders.
- **Remote project-command shapes (surface ③ + the surface ① proxy)** — `project_command.py`:
  `ProjectView` / `ProjectListResponse` / `ProjectCommandRequest` / `ProjectCommandResult`, the
  flat wire shapes for `GET/POST /environments/{envId}/projects[/{verb}]` (D152) — listing an
  env's projects and running `kc project <verb>` in an env pod. Flat by design so, unlike
  `project.py`, it joins the worker Go-codegen closure.
- **MCP tool definitions** — `mcp.py`: the source the worker serves verbatim as its MCP
  `tooldefs.json` artifact.
- **Worker input contract** (non-HTTP) — `worker_input.py`: `WorkerEnvConfig`, the per-env
  ConfigMap the controller authors and the worker reads at startup.
- **Repo-owned manifest** (non-HTTP) — `manifest.py`: parsed `.kubecoder/config.yaml`.
- **Repo build-unit manifest** (non-HTTP) — `project.py`: parsed `.kubecoder/project.yaml`, the
  curated build/test/lint/setup entry points (D148). `kc`-parsed (worker Go), not controller-parsed
  like `config.yaml`, and deliberately outside the Go-codegen closure — see
  [project-manifest.md](project-manifest.md).
- **Errors (all surfaces)** — `problem.py`: the RFC 9457 problem+json body.

Beyond the three HTTP surfaces, the package thus also describes several non-HTTP contracts:
the worker input ConfigMap, the manifest, the MCP `tooldefs.json` artifact, the SSE
notification forward, and the persisted-file shapes (`runtime-state.json`,
`worker-status.json`).

Every model is re-exported from `__init__.py` and listed in `__all__`; add new models to
both, and remove them from both when deleted (no re-exports left at old paths).

## The mirroring rule

This package and `../../KubeCoderSpecs/api/*.md` are one unit of change. A field added,
renamed, retyped, or removed here must be reflected in the matching markdown contract and in
every app that imports the model — in the same change. A **required** field additionally
breaks every hand-written camelCase fixture across the workspace suites; the full
`uv run pytest` is what proves you found them all. A change to a model in the **worker
codegen closure** additionally requires regenerating the Go projection; see
[go-codegen.md](go-codegen.md). The model docstrings cite the relevant spec file and `Dxxx`
decisions; keep those citations accurate when you edit.
