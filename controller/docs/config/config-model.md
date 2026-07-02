# Configuration model

The controller's configuration is two layers (`config.py`), distinct from the wire models
([contracts.md](../architecture/contracts.md)).

## The config file

`ControllerConfig` is parsed from a YAML ConfigMap the chart mounts (D058). It is a `ConfigModel` —
camelCase authoring keys, snake_case fields, `extra="forbid"` (so an unknown key is a loud startup
error, and a key the chart renders must have a matching field). It carries: the profiles, the service
catalog, the toolchain catalog, the secret catalog (ESO key names), the namespace whitelist, env-pod
placement (affinity/tolerations), storage roots, images, the per-node admission caps, the
default-manifest knobs, the kube-access write defaults, the `externalBaseUrl`, and the projected
`timezone`.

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
  pass-through, never validated.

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

## Operational settings

`Settings` is read from the pod **environment** (not the file): the surface-① API token, the
controller's read-only GitHub token, the ESO catalog Secret name, the event callback fan-out URLs +
secret, the namespace, and the node name (downward-API `spec.nodeName`, used by
[admission](../lifecycle/admission.md)). The split is deliberate — versioned controller-owned
definitions in the file, per-deployment secret-backed bits in env vars.
