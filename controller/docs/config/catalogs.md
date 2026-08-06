# The service and toolchain catalogs

The two operator-curated catalogs registered on `ControllerConfig` (`config.py`) — what an entry
declares and how the controller validates it. Both are optional and default-empty, and both are
picked up by a repo's `.kubecoder/config.yaml` by name. The file that carries them and its load
guards are [config-model.md](config-model.md); what the composer builds out of an entry is
[sidecars.md](../kubernetes/sidecars.md) and
[build-toolchains.md](../kubernetes/build-toolchains.md).

## Services are raw Kubernetes container YAML (D029)

`services: dict[str, ServiceConfig]`. Each entry is:

- **`container`** — a raw `dict[str, Any]` k8s sidecar spec carrying the image, `resources`, `env`
  and command. One authoring format for everything in the pod, no invented Pydantic mirror of a k8s
  container; the composer copies it and adds only the mounts and env it owns.
- **`subfolder`** and **`dataPath`** — the env's `sidecars/<subfolder>` directory is
  hostPath-mounted into the sidecar at `dataPath`, so the service's data survives a pod restart or
  a stop/start (D065). `dataPath` is optional, and omitting it is the deliberate way to declare an
  **ephemeral** service: its writes land in the container layer and are lost on restart. Layout:
  [storage-and-metadata.md](../state/storage-and-metadata.md); the mounts:
  [mounts.md](../kubernetes/mounts.md).
- **`ports`** — `ServicePort` pairs of `port` plus an L4 `type` (default `tcp`). They are the
  catalog's declaration of what a port *is*: a repo exposes a service port by number, and the
  composer reads the type from here (`tcp` when the number is unlisted) to build the env Service's
  entries. They are also what `GET /catalog` advertises.
- **`secrets`** — `{ENV_VAR: catalog-key}`, the ESO catalog keys this service needs on its sidecar.
  Below.

The shipped catalog covers Postgres, OpenSearch, MinIO, RabbitMQ (D065) and a git-backed Terraform
HTTP state backend.

## A service entry may declare the catalog secrets its sidecar needs (D196)

`secrets` maps an env-var name to a secret-catalog key, and the composer projects each as a
`secretKeyRef` against the controller's **configured** catalog Secret — the same `_catalog_ref` the
dev container's own projection uses, so the Secret's name is resolved from
`Settings.catalog_secret_name` and never written a second time
([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)). The alternative — authoring
raw `secretKeyRef`s into the entry's `container.env` — needs no controller field but hardcodes that
name in the chart.

**The projection is not gated on the selecting environment's `capabilities`.** A catalog entry is
operator-curated, so an environment that selects the service receives whatever keys the entry names.
`github-rw` is the case that makes this concrete: the *dev container* receives it as `GH_TOKEN` only
when the manifest's `capabilities.github` is `rw`, while a service entry naming it hands its sidecar
that token whatever the environment declares. The bound is the operator's curation of the catalog,
not the repo's manifest.

**A declared key the live catalog does not hold drops the whole service** — sidecar, data directory,
exposed ports and instruction blurb — with a warning, and the environment still starts. The two
rejected alternatives are why: omitting just the env var leaves a sidecar that starts and then fails
every request, and failing composition lets one bad catalog seed take down every environment
selecting the service. The rule and its two enforcement sites are
[manifest-guards.md](../lifecycle/manifest-guards.md).

The env-var **name** is guarded at startup, the catalog **key** deliberately is not
([config-model.md](config-model.md)): a bad name is an operator typo the API server would otherwise
turn into a per-environment bring-up failure, while a key the catalog lacks is the degrade above.

Nothing about a service's secret declarations reaches `GET /catalog`: `CatalogServiceView` carries
`name`/`description`/`ports` only (D182, D183).

## Toolchains and the manifest's `{use:}` selector (D115)

`toolchains: dict[str, ToolchainConfig]` registers reusable tool images exactly as `services` does,
and a repo selects one from its manifest `tools` list with a `{use: <name>}` selector — the same
selector pattern as a service. The point of the catalog is curation: one entry, many repos, against
an inline `ManifestTool`, which is a repo-private one-off.

`ToolchainConfig` parallels `ServiceConfig` minus the service-data fields — a toolchain owns no
`sidecars/<subfolder>`, so it has neither `subfolder` nor `dataPath`. In their place it may carry
**`homeOverlays`**: env-wide persistent overlays that join the per-env persistent home tier, mounted
per [home-and-overlays.md](../kubernetes/home-and-overlays.md). `ports` reuse `ServicePort`,
resolved the same way, for the rare toolchain that listens.

Its `container` is a raw k8s spec like a service's, with one carve-out: **a toolchain may not declare
`command` or `args`.** The composer authors every tool sidecar's command itself — the exec daemon
that both makes the container reachable and holds it open
([sidecars.md](../kubernetes/sidecars.md)) — so a declared one would fight it. The guard is
present-in-any-form, an empty list included, and it refuses controller startup. A `services` entry
keeps its `command`: a service sidecar runs its own workload and gets no daemon.

The remaining fields are declared here and consumed elsewhere:

- **`activationWrapper`** (an `argv` exec-prefix whose `argv[0]` is an executable path in the
  toolchain image) and **`shmSize`** (the `emptyDir` `sizeLimit` for the sidecar's oversized
  `/dev/shm`) mirror the inline `ManifestTool` fields exactly (D117), so a curated toolchain gains
  the same tool-container parity knobs a repo-private one has.
- **`shell`** (default `"bash"`) and **`skipParityChecks`** are the per-tool run properties
  delivered to the worker's `cexec`; **`minimal`** (default `false`) is the declaration that flips
  the entry from the parity shape to the `/work`-only build shape, and **`buildScript`** plus
  **`busyboxShareImage`** are the two feature fields that shape consumes (D144). All five:
  [build-toolchains.md](../kubernetes/build-toolchains.md).

## Catalog entries are validated at load

`ToolchainConfig` validates itself, raising `ValidationError` that `load_config` reports as a
`ConfigError` — the same startup refusal as the memory-limit guard, so a bad catalog fails at deploy
rather than at pod composition:

- a present `shmSize` is a **positive** Kubernetes quantity — a number optionally suffixed
  `Ki/Mi/Gi/Ti` or `k/M/G/T`, so `1.5Gi` passes and `0`, `512MB`, `512 Mi` do not;
- a present `activationWrapper` is a non-empty `argv` whose `argv[0]` is not blank (set-but-empty is
  a mistake, not a synonym for absent);
- `shell` is non-blank, since `cexec` would otherwise run the remote command under an empty login
  shell;
- `minimal: true` carries **both** `buildScript` and `busyboxShareImage`, and neither appears
  without it — a half-declared minimal tool and a parity toolchain carrying fields nothing reads are
  both refused;
- `container.env`, if present, is a list of mappings each carrying a non-empty string `name`. The
  parity composer merges the controller's authoritative env block by iterating that list and reading
  `entry["name"]`, so guarding the shape here turns an opaque composition-time crash into a startup
  message.

Two neighbouring rules stay out of these models, and both are
[manifest-guards.md](../lifecycle/manifest-guards.md)'s: a repo naming a catalog entry the
deployment does not define is **degraded, not refused**, and the fixed keys the controller itself
needs from the *secret* catalog are a deployment invariant of their own.

## `description` is operator-facing; `instructions` is agent-facing (D183)

Both `ServiceConfig` and `ToolchainConfig` carry two free-text fields that never mix. Both default
to `""`, so an entry is valid with neither set and an unset `description` renders as an empty blurb
rather than blocking a deploy.

**`description`** is a one-line blurb served by `GET /catalog` and rendered by `kc catalog` (D182,
[api-boundary.md](../architecture/api-boundary.md)), so an operator authoring
`.kubecoder/config.yaml` can see what a catalog name is for. It is **never projected into the env
pod** — the composer reads only `.instructions`.

**`instructions`** is the guidance the controller projects into the env pod, where `kc env describe`
surfaces it so *Claude* knows what a service or tool does (D147,
[env-configmap.md](../kubernetes/env-configmap.md)) — it is **not** written into the pod's CLAUDE.md.
It is sourced from the shared catalog, so the same text renders in every env that uses the entry.
