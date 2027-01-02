# Environment variables on the composed containers

What the controller projects as `env` onto the dev container and onto tool sidecars. Two builders
own it — `_dev_env` and `_tool_sidecar_env` — and between them they decide what a process in the pod
can see without asking the control plane. A catalog service sidecar gets one platform variable, the
env id, composed in `_service_sidecar` ([sidecars.md](sidecars.md)); the trust boundary below covers
it. The naming rule every KubeCoder-owned variable follows is
[env-var-naming.md](../../../docs/conventions/env-var-naming.md) (D106).

## The dev container's platform block

`_dev_env` is the **single site** that builds the dev container's list, and every platform name in it
is a literal there. It emits, in order:

- `HOME`, the projected `TZ`, and a `PATH` that leads with `/opt/kubecoder/bin` and its
  `imagebuilder` subdirectory, so everything the worker ImageVolume carries — `worker`, `cexec`,
  `kc`, and the `kaniko` client that cannot sit at the image root — resolves by bare name
  ([worker-delivery.md](worker-delivery.md));
- `KUBECODER_ENVIRONMENT_ID`, `KUBECODER_CONTROL_PORT`, `KUBECODER_WORK_ROOT`,
  `KUBECODER_CONTROLLER_URL`, `KUBECODER_MANUAL_URL` — the operator manual's public address,
  `/help/` under [KubeCoder's own](../architecture/own-address.md) as that stands when the pod is
  composed; derived rather than configured, so no deployment carries a key of its own for it, and
  **omitted** while KubeCoder has no address — and the two path pointers `KUBECODER_ENV_JSON` /
  `KUBECODER_TOOL_ACTIVATION_JSON` into the mounted ConfigMap
  ([env-configmap.md](env-configmap.md));
- `KUBECODER_IMAGE_BUILDER_SOCKET`, the dev-side path of the builder's socket, **omitted entirely**
  when the environment composes no builder — the `kaniko` client reads that absence as "this
  environment has no image builder" and says so, rather than statting a path and guessing
  ([image-builder.md](../../../docs/platform/image-builder.md));
- the VS Code tunnel data-dir variables (`VSCODE_CLI_DATA_DIR` and its two keychain flags);
- `KUBECODER_CONTROL_TOKEN` and `KUBECODER_ENV_TOKEN` as `secretKeyRef`s to the per-env Secret;
- `KUBECODER_ENVIRONMENT_NAME`, **omitted entirely** when the env has no display name — never an
  empty string, because the worker keys the runtime name file on the variable's absence;
- `KUBECODER_MCP_URL` (a plain value, keeping the controller Deployment's own name for the same
  fact) and `KUBECODER_MCP_TOKEN` (a `secretKeyRef` to the MCP adapter's own Secret, referenced by
  name — not a catalog key), **both or neither**: emitted only where the `fleetAdmin` capability
  resolves, so the registration the policy render writes can never name a variable the pod lacks;
  the endpoint alone also reaches the policy-render init, which writes it into that registration
  ([fleet-admin.md](../../../docs/platform/fleet-admin.md));
- `GH_TOKEN` by GitHub level, as a `secretKeyRef` into the catalog Secret
  ([secrets-and-kubeconfig.md](secrets-and-kubeconfig.md)).

That every name is a literal in one function is load-bearing. `kubecoder-contracts` defines the
reserved-name set both `env` authoring levels validate against but cannot import the controller to
check it, so the tie is enforced from this side: a controller test composes real dev containers and
asserts every emitted name is either covered by the reserved rule or declared by its own fixture. A
platform variable added here without being reserved fails that suite rather than becoming shadowable.

## Plain `env` at two levels, merged onto the dev container (D167)

On top of the platform block the dev container carries the operator's and the repo author's own
non-secret variables, from two authoring levels: the profile's setup-wide `env`
([config-model.md](../config/config-model.md)) and the manifest's per-project `env`. Both are
`{name, value}` pairs only — no `valueFrom` at either level.

The merge is **by name**: the profile's entries first, the manifest's replacing any name declared at
both levels, names present at only one level unioned in. Both inputs are already duplicate-free — the
manifest by its own parse-time validator, the profile by a startup guard — so the merge needs no
duplicate policy beyond that precedence.

Because a platform-owned name is refused at **both** levels, a user entry can never collide with a
platform entry, so the projection is a plain concatenation with no defensive filtering and no
ordering trick. That property is exactly what breaks if either validation is weakened. The one
ordering choice that *is* deliberate: the merged set goes **above** the `manifest.secrets` catalog
refs, because an author may legally name the same variable in both `env` and `secrets` — neither name
is platform-owned and no rule forbids it — which puts both entries in the list, and this order leaves
the `secretKeyRef` entry last rather than a plain value.

A catalog of allowlisted `env` names, symmetric with `manifest.secrets`, is rejected on principle
rather than overlooked. A catalog exists to allowlist names against a **second store**:
a list of secret names would say what the controller admits while the Secret is what actually
exists, and nothing would cross-check the two. An `env` block has no second store — it *is* the truth,
written where it is declared — so an opt-in-by-name indirection would buy no safety and reintroduce
exactly that drift.

The merged set reaches the **dev container only**. Service, toolchain and inline-tool sidecars are
excluded because a catalog entry already carries its own raw `container.env`; tools still see the
values, because the worker's `cexec` mirrors the dev container's environment into the sidecar it
execs into, through its own denylist ([cexec.md](../../../worker/docs/cexec.md)). A change to the
merged set reaches a running env only through a [restart](../lifecycle/restart.md) — variables are
baked into the pod spec, so a running pod cannot absorb one in place.

## Deployment-wide catalog secrets (D275)

Below the merged plain set and the deployment's own plain values
([below](#deployment-wide-plain-values-d280)), `_dev_env` appends the deployment's own catalog
secrets: the top-level `controllerConfig.secrets` map, `ENV_VAR → catalog key` in a manifest
`secrets`'s shape, each projected by the same `secretKeyRef` into the catalog Secret
([secrets-and-kubeconfig.md](secrets-and-kubeconfig.md)) onto **every** env's dev container, with
nothing in the repo. It is where a credential every environment needs lives — a CI token, an MCP
server's bearer — instead of being repeated in every repo's manifest. The variables are all it
delivers: wiring one into a tool's own config (an MCP server entry in `~/.claude.json`) is the
operator's, and the worker writes nothing into that file for it (D138). Only the manifest's own
`secrets` refs come after these entries.

- **The repo's declaration wins, with no refusal.** `_deployment_secrets` drops every name the
  manifest declares itself, in `secrets` or in plain `env`, so the dev container carries the repo's
  entry and never both. Dropping is what makes the repo win: its plain `env` sits above these
  entries, where a later entry of the same name would otherwise win. A refusal instead would break
  every repo already naming the variable the day the deployment adopts it, and the override is how a
  project that needs a different key gets one.
- **The dev container only**, like a manifest's `secrets`: no service, toolchain or inline-tool
  sidecar carries them. A tool still sees them through `cexec`'s env mirror, like the rest of the
  dev container's environment.
- **Names are guarded at load, keys at composition.** `config.assert_deployment_env_names` refuses
  controller startup on a name that is not POSIX, is platform-owned — these entries sit below the
  platform block, where a repeat would silently win — repeats a profile `env` name, or is also a
  deployment-wide plain value ([config-model.md](../config/config-model.md#startup-guards)); with
  the manifest drop above, that keeps this list disjoint from everything above it. The catalog keys
  are required of the catalog as a whole, even of an env that declares the variable itself (D176,
  [secrets.md](../../../docs/conventions/secrets.md)), and a key the composition's catalog-name set
  does not offer is dropped — `_kubeconfig_projections`' floor gate, which keeps every one of them
  off the recovery pod ([recovery-mode.md](../lifecycle/recovery-mode.md)).
- **Deployment-wide, not per-profile.** The map changes only with a deploy, and reaches each env at
  its next recomposition — for a running env, the deploy's own
  [upgrade roll](../lifecycle/upgrade-roll.md).

## Deployment-wide plain values (D280)

Between the merged plain set and the catalog secrets above, `_dev_env` appends the deployment's own
plain values: the top-level `controllerConfig.env` map, `ENV_VAR → value`, each set as a literal
`value` on **every** env's dev container, with nothing in the repo. It is the secrets map's sibling
for a value that is no secret — a coordinate every environment needs, such as a CI server's base
URL — which is written in the clear in the deployment's own values and takes no catalog key. Unlike
a profile's `env`, which reaches the envs on that profile, it reaches every env whatever its
profile. The secrets map's rules hold for it, minus the catalog:

- **The repo's declaration wins, with no refusal.** `_deployment_env` drops every name the manifest
  declares itself, in plain `env` or in `secrets`, for the reason the secrets map drops them.
- **The dev container only.** No service, toolchain or inline-tool sidecar carries them; a tool sees
  them through `cexec`'s env mirror.
- **Names are guarded at load.** `config.assert_deployment_env_names` refuses the same names for
  both maps — not POSIX, platform-owned, or a profile `env` name — and a name declared by both maps,
  the deployment declaring one variable twice. The two deployment-wide lists are therefore disjoint
  from each other and, with the manifest drop, from everything above them.
- **The recovery floor carries them.** A literal references no catalog key, so `_deployment_env`
  has no catalog gate and the floor composes them like the default profile's own `env`
  ([recovery-mode.md](../lifecycle/recovery-mode.md)).
- **`GET /catalog` does not list them.** Its `deploymentSecrets` inverts the secrets map alone, so
  `kc catalog` names none of these values; a repo that needs a different value declares the name
  itself.
- **Deployment-wide, not per-profile**, reaching each env at its next recomposition like the secrets
  map.

## The `KUBECODER_*` platform block on tool sidecars (D181)

`_tool_sidecar_env` prepends the parity `HOME` plus a **seven-member `KUBECODER_*` block** to every
tool sidecar — inline `ManifestTool` and `{use:}` toolchain alike — so a container reached by `cexec`,
by a bare `kubectl exec`, or through its own entrypoint holds the same control-plane identity the dev
container does, set by the kubelet rather than smuggled in through a shell. Its members:

- four **plain vars** carrying the dev container's values — `KUBECODER_ENVIRONMENT_ID`,
  `KUBECODER_CONTROL_PORT`, `KUBECODER_WORK_ROOT`, `KUBECODER_CONTROLLER_URL`;
- **`KUBECODER_TOOL_NAME`** — the sidecar's own container name, which has no dev-container
  counterpart;
- two **`secretKeyRef`s**, `KUBECODER_CONTROL_TOKEN` and `KUBECODER_ENV_TOKEN`, the same refs to the
  per-env control Secret the dev container gets. The kubelet resolves them in-pod, so no token value
  is copied into a ConfigMap or the pod spec and the pod's ServiceAccount gains no RBAC.

The block is the tool sidecars' alone. A catalog service sidecar carries its first member,
`KUBECODER_ENVIRONMENT_ID`, and none of the rest (D289,
[sidecars.md](sidecars.md#a-service-may-mount-work-and-every-service-learns-its-env-id-d289)).

Each member **overrides** an author-declared variable of the same name, and the override is
**total**: every member is emitted unconditionally, so the set dropped from the tool's declared env
always equals the set emitted. An author entry named like a block member can therefore never survive
into the pod spec through a member that is only sometimes present. `HOME` is the dev container's home
and an author or toolchain `HOME` never wins. An inline tool's entries are re-emitted as
`{name, value}`; a toolchain's raw `container.env` passes through verbatim, any out-of-block
`valueFrom` preserved.

Four of the dev container's variables are deliberately left out. `KUBECODER_ENV_JSON` and
`KUBECODER_TOOL_ACTIVATION_JSON` are pointers, not identity: both readers fall back to the
`/etc/kubecoder` paths when the variable is unset, and a tool sidecar mounts that ConfigMap through
the parity stack ([sidecars.md](sidecars.md)), so the channels are readable there without them.
`KUBECODER_ENVIRONMENT_NAME` is **stale by
construction**: baked into the pod spec it can never learn a rename, and no worker runs in the
sidecar to refresh it, so projecting it would put a knowingly-wrong value right beside the live
source — the worker-maintained `/run/kubecoder/env-name` file (D113), which every parity sidecar
mounts read-only ([mounts.md](mounts.md)). `KUBECODER_MANUAL_URL` is left out on absence-tolerant
terms of its own: of its two readers only one exists in a sidecar — the per-env preamble renders in
the policy-render init, which carries the variable itself — and `kc`'s help footer is omitted where
the variable is unset, so a sidecar that never sees it loses a pointer rather than an ability.

### How an existing env picks the block up

The block is baked into the pod spec, so an env whose pod predates it acquires it the way every
composed change arrives: the next time its pod is recreated — a
[restart](../lifecycle/restart.md), a Stop then a Start, or the deployment's
[upgrade roll](../lifecycle/upgrade-roll.md). There is no separate migration path, and nothing
detects the difference or needs to.

Most members cannot change under a live pod anyway: the env id is immutable for the env's life, the
tool name changes only when the tool does, and the port and work root are deployment constants.
`KUBECODER_CONTROLLER_URL` is the one that is config-derived, so changing `internalBaseUrl` leaves
every running env's tool sidecars holding the old URL until each pod is recreated.

## The trust boundary this draws

The control token and the platform identity reach the **dev container** and **tool sidecars**
natively, kubelet-set, so nothing running in a container can spoof them. A **service sidecar**
receives the env id alone — no token, no other member of the block, and a catalog entry may declare
no `KUBECODER_` name of its own — and the **image-builder sidecar** receives no `KUBECODER_*` at
all, carrying no `env` list; neither is forwarded any by `cexec`, which drops the whole prefix from
its env mirror. That is the sidecar-env half of the pod-internal trust model — the mirror's half is
[cexec.md](../../../worker/docs/cexec.md) and the model's root topic is
[pod-internal-trust.md](../../../docs/platform/pod-internal-trust.md) (D136).
