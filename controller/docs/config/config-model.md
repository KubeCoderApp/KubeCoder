# Configuration model

The controller's configuration is two layers (`config.py`), distinct from the wire models
([contracts.md](../architecture/contracts.md)).

## The config file

`ControllerConfig` is parsed from a YAML ConfigMap the chart mounts (D058). It is a `ConfigModel` —
camelCase authoring keys, snake_case fields, `extra="forbid"` (so an unknown key is a loud startup
error, and a key the chart renders must have a matching field). It carries: the profiles, the service
catalog, the toolchain catalog, the namespace whitelist, env-pod placement (affinity/tolerations),
storage roots, images, the per-node admission caps, the default-manifest knobs, the kube-access write
defaults, the `externalBaseUrl`, the optional `headlampLogsUrl`, and the projected `timezone`.

It does **not** carry the secret catalog. The admissible secret names are the **key set of the live
ESO-materialised catalog Secret**, read per composition — one declaration, not a chart-supplied copy
of one ([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)). Only the Secret's
*name* is configured, and that is an operational setting (`Settings.catalog_secret_name`), not a
config-file key. `extra="forbid"` is what makes the removal safe to land ahead of the chart: a
controller still handed `secretCatalog` refuses to start, loudly, instead of booting with an empty
admissible set and refusing every environment's secrets.

Two authoring choices matter:

- **Container specs are raw Kubernetes YAML.** The dev container (`mainContainer`, D030) and each
  catalog service `container` (D029) are kept as raw `dict[str, Any]` and composed into the pod
  ([pod-composition.md](../kubernetes/pod-composition.md)) — one authoring format for everything in the
  pod, no invented Pydantic mirror of a k8s container. The catalog ships Postgres/OpenSearch/MinIO/
  RabbitMQ with per-env persistence via `dataPath` (D065).
- **Startup guards.** `load_config` refuses to start unless every profile/service/toolchain container
  sets `resources.limits.memory` (the admission memory figure is sourced from it, so a missing limit is
  a fatal config error, not a silent default — D030), **every toolchain container declares an explicit
  `command`** (toolchains never default it — D115; see below), the `defaultProfile` exists, and
  `externalBaseUrl` is a valid http(s) origin with a host (so a malformed value refuses startup rather
  than minting a broken tunnel link — D089). `timezone` is a deliberate exception: a verbatim
  pass-through, never validated. So is **`headlampLogsUrl`** — the optional, opaque Headlamp
  container-logs deep link whose literal `{env_id}` token `GET /logs/{envId}` substitutes to build
  its redirect target ([api-boundary.md](../architecture/api-boundary.md) — D171). It is the **only**
  operator-set value on that path: the browser-facing link consumers render is derived from
  `externalBaseUrl` and surfaced as `Environment.logsUrl`, and its presence is keyed on this key
  being set, so an unset `headlampLogsUrl` means both a 404ing route and a null `logsUrl`. It carries a
  default (unset ⇒ that route 404s) because the config is `extra="forbid"` and chart-delivered: a
  *required* key would refuse startup until the chart delivered the value. Being operator-owned and
  un-validated, a template with no `{env_id}` token is redirected to verbatim, never refused.

## A profile does not list capabilities (D161)

A profile carries `mainContainer`, `env` (below), `codeTunnel` and `claudeCode` — and **no
`capabilities` list**.
Claude Code and the code tunnel are **primary features of the system**: every env has them, so a
per-profile listing of which ones exist carried no information. It is deleted, not deprecated.

What that removed, end to end:

- **`ProfileConfig.capabilities`** and the chart values line that fed it. `ConfigModel` is
  `extra="forbid"`, so a profile that still authors `capabilities:` now **refuses to start** — chart
  and controller are one coupled pair
  ([deploy-operations.md](../../../docs/operations/deploy-operations.md)).
- **The code-tunnel composition gate.** The worker's env config now always carries its tunnel block;
  it used to be emitted only when the profile listed `code-tunnel`, which also made it asymmetric with
  `claudeCode.autoStart`, which was never gated. A `409 capability-unavailable` from the worker remains
  the correct answer to an env config carrying no tunnel block — that shape is still legal, it is just
  no longer produced from this cause.
- **The two value-free `enabled` booleans on the wire.** `capabilities.claudeCode.enabled` and
  `capabilities.codeTunnel.enabled` were derived from the profile list and so were constant `true`;
  nothing read them (the bot's tunnel button is gated on tunnel *state*, D089). They are gone from the
  env API and from the event payloads that serialize the same `Environment`, and `ProfileItem` no
  longer returns a `capabilities` array on `GET /profiles`.

**Everything value-bearing in the env `capabilities` object stays** — `claudeCode.sessionState`,
`codeTunnel.autoStart` / `state` / `url`, `github.level`, and the `samba` member. That object is not a
listing of what exists; it is the env's live capability **state**.

Two unrelated things share the word and are untouched: the **manifest's** `capabilities` (github level
+ kube write grants, D085) and the **worker's** capability handlers and `/capabilities/code-tunnel*`
routes.

## A profile's setup-wide `env` (D167)

`ProfileConfig.env` is a list of `{name, value}` pairs the operator authors in the chart — the
setup-wide half of the two-level plain-variable surface whose merge and projection are in
[pod-composition.md](../kubernetes/pod-composition.md). It defaults to empty, so an existing chart
profile that declares none parses unchanged.

**It is a field of the profile, a sibling of `mainContainer` — deliberately not a key inside it.**
The composer copies the profile's raw `mainContainer` dict and then **assigns** the dev container's
`env` over it wholesale, so anything authored under `mainContainer.env` is discarded before it can
reach the pod. A sibling field sidesteps that entirely; it is not a stylistic preference.

The pair model is the contracts one both levels share (`ManifestEnv`), so the two authoring
surfaces are one shape. Being `extra="forbid"`, it rejects `valueFrom` as an unknown key — plain
values only, with secret material keeping its own path through `manifest.secrets` → `secretKeyRef`
([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)).

**A third startup guard, `assert_profile_env_names`**, joins the memory-limit guard and the
`defaultProfile` check in `load_config`. It refuses startup — one `ConfigError`, so the bad chart
value surfaces at deploy rather than at first create — when a profile `env` entry:

- names a variable **the platform owns** (the `KUBECODER_` prefix, or one of the fixed unprefixed
  names the composer projects). Refused, never silently discarded: a dropped entry is the drift
  class this surface exists to avoid.
- **repeats a name** within its own profile, rather than resolving last-one-wins.
- uses a name that is **not a valid POSIX environment-variable name** — extending D134's
  validate-at-parse principle, since the name becomes an environment variable on the same
  container. The pattern requires a leading letter or `_`, so the blank/empty case is subsumed.

Both shared rules are **imported** from `kubecoder-contracts` (`is_platform_env_name`,
`is_valid_env_var_name`), which is what stops this level and the manifest level from disagreeing
about what the platform owns or what a well-formed name is. Offenders accumulate per rule across
**all** profiles and are reported in one error, in the `assert_memory_limits` style — an operator
fixing chart values gets every offending entry in one message, not one more per redeploy.

The rule reaches **only** this field. A catalog `ServiceConfig`/`ToolchainConfig` `container` is a
raw Kubernetes spec (D029) and its `container.env` names are untouched, so the shipped catalog's
dotted names (`discovery.type`, `plugins.security.disabled`) keep loading.

## The toolchain catalog

The **toolchains** catalog (`toolchains: dict[str, ToolchainConfig]`, D115) is an operator-curated set
of reusable tool images, registered exactly like the **service** catalog (optional, default-empty) and
selected from a repo's manifest `tools` list by a `{use: <name>}` selector — the same selector pattern
as `services`. A `ToolchainConfig` parallels `ServiceConfig`: one raw Kubernetes `container` dict (D029)
carrying the image / `resources` / `env` and the keep-alive `command`/`args`, plus the structured
siblings `homeOverlays` (env-wide persistent home overlays — see
[pod-composition.md](../kubernetes/pod-composition.md)) and optional `ports` (reusing `ServicePort`).

Three things distinguish it:

- **vs services** — a toolchain has **no** `subfolder`/`data_path`: it has no service data folder (it
  adds no `sidecars/<subfolder>`), and instead may carry `home_overlays` that join the per-env
  persistent home tier.
- **vs inline tools** — a toolchain is curated + reusable (one catalog entry, many repos select it),
  where an inline `ManifestTool` is a repo-private one-off. An inline tool defaults its keep-alive
  `command` to `cat`; a toolchain **never defaults** — the operator authors the explicit keep-alive
  command (e.g. `sleep infinity`) in the raw `container` dict, and `load_config` refuses to start if a
  toolchain omits its `command` or its `resources.limits.memory`. The composer injects no `cat`/`tty`
  default onto a toolchain sidecar.

`ToolchainConfig` also carries two optional fields that **parallel the committed `ManifestTool`**
(D117), so a curated toolchain gains the same tool-container parity knobs an inline tool has (see
[pod-composition.md](../kubernetes/pod-composition.md)):

- **`activationWrapper`** (`list[str] | None`, snake `activation_wrapper`) — an `argv` exec-prefix the
  worker's `cexec` prepends to a remote command in this sidecar; `argv[0]` is an executable path in the
  toolchain image. Default absent.
- **`shmSize`** (`str | None`, snake `shm_size`) — the `emptyDir` `sizeLimit` for the sidecar's oversized
  `/dev/shm`. Default absent.

Both are validated at startup, **mirroring `ManifestTool` exactly** (the shm-quantity regex is
duplicated controller-side rather than imported from the private contracts name): a present `shmSize`
must be a positive Kubernetes quantity — a number optionally suffixed `Ki/Mi/Gi/Ti` or `k/M/G/T`, so
`1.5Gi` is accepted but `0`/`0.0`/`512MB`/`512 Mi`/malformed are rejected — and a present
`activationWrapper` must be a non-empty `argv` whose `argv[0]` is not blank. A violation is a
`ValidationError` → `load_config` `ConfigError` → startup refusal, the same fail-loud posture as the
memory-limit guard.

`ToolchainConfig` carries four more **catalog-only** fields (D144, all four **not** on the repo
`ToolchainSelector`), documented in full with the composition they drive in
[build-toolchains.md](../kubernetes/build-toolchains.md):

- **`shell`** (`str`, default `"bash"`) and **`skipParityChecks`** (`bool`, default `false`) — the
  operator-curated **run properties** delivered to the worker's `cexec` on the off-wire
  tool-activation channel ([pod-composition.md](../kubernetes/pod-composition.md)): the login shell
  `cexec` runs the remote command under (a near-scratch build image ships only `sh`), and whether
  `cexec` suppresses its advisory passwd/HOME parity warnings (busybox has no `getent`). The `"bash"`
  default literal is kept in lockstep with `podcomposer.DEFAULT_TOOL_SHELL` (the inline-tool fold
  default), the same duplication posture as the `shmSize` regex.
- **`buildScript`** (`str | None`, ConfigMap name) and **`busyboxShareImage`** (`str | None`, image
  ref) — the **isolated-build-tool** pair. Present **together** they flip the toolchain from the
  D117 tool-container-parity shape to the isolated `/work`-only kaniko shape (a root build tool with
  a chart-delivered `build.sh` + a busybox share, dropping the whole home/parity stack); both absent
  (the default) leaves the parity path untouched.

Two more startup validators extend `_validate_toolchain`, fail-loud like the above: a
blank/whitespace-only `shell` refuses startup, and declaring exactly **one** of
`{buildScript, busyboxShareImage}` without the other (an incompletely-declared isolated tool) refuses
startup. The isolated toolchain **container** stays in the `assert_memory_limits` loop unchanged, so
it is still guarded for `resources.limits.memory` + an explicit `command`.

## Catalog `description` vs `instructions` (D183)

Each catalog `ServiceConfig`/`ToolchainConfig` carries **two** free-text fields that never mix:

- **`description`** — a one-line, **operator-facing** blurb served by `GET /catalog` / `kc catalog`
  ([api-boundary.md](../architecture/api-boundary.md), D182), so an operator authoring
  `.kubecoder/config.yaml` can see what each catalog name is for. It is **never projected into the
  env pod** — the pod composer reads only `.instructions`
  ([pod-composition.md](../kubernetes/pod-composition.md)).
- **`instructions`** — the **agent-facing** CLAUDE.md guidance the controller projects into the env
  pod so *Claude* knows what a service/tool does (D147). It keeps that job entirely; `description`
  adds nothing to it and takes nothing from it.

Both default to `""`, so the fields land ahead of the chart that populates them — the catalog
`description` strings are a cross-repo deploy tail the operator applies to the chart values, not a
controller change. Until they are populated, `kc catalog` renders empty descriptions, which is why
the mechanism (a description flowing config → `/catalog`) is what is tested, not the content.

## Operational settings

`Settings` is read from the pod **environment** (not the file): the surface-① API token, the
controller's read-only GitHub token, the ESO catalog Secret name, the event callback fan-out URLs +
secret, the namespace, the node name (downward-API `spec.nodeName`, used by
[admission](../lifecycle/admission.md)), and this controller's **deployment id**. The split is
deliberate — versioned controller-owned definitions in the file, per-deployment secret-backed bits in
env vars.

### `KUBECODER_DEPLOYMENT_ID` — the controller's deployment identity

`deployment_id` is *this* controller deployment's identity, resolved **once at settings load** and
carried as a per-process constant (nothing re-reads it). The chart stamps the controller pod template
with a `deployment` annotation that is re-rendered — and so changes — on **every** helm deploy, and
hands it back to the container by downward API (`fieldRef: metadata.annotations['deployment']`). It is
therefore a pod-environment value like `KUBECODER_NAMESPACE`/`KUBECODER_NODE_NAME`, **not** a
`controller.yaml` key. The value is **opaque: compared, never parsed** — it happens to be a UTC helm-
render timestamp today (`2026-07-13 09:41:07Z`, embedded space and all) and the mechanism must not
care. Two processes of the same pod (a crash-restarted container) keep the same id.

**Missing or blank ⇒ a fresh per-process id, logged at `warning`.** A `fieldRef` to an annotation key
that isn't there resolves to the *empty string* and the pod still starts, so a dropped or renamed chart
annotation reaches the controller as a blank value — which, taken at face value, would compare equal to
every other deployment's blank id. Instead the controller mints a per-process id and says so loudly
(naming the env var and the consequence); a sourced id logs at `info` and never warns. Startup is never
refused over it — unlike the config-file guards, this value has a safe degradation: the deploy-time env
roll falls back to rolling *every* env on *every* controller start. Over-rolling is wasteful;
under-rolling would leave envs on a stale worker, which is the hole the roll exists to close.
