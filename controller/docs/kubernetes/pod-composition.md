# Pod composition

`PodComposer` (`podcomposer.py`) maps `(env-id, repo, manifest, control token)` + controller config
to the Kubernetes objects the controller applies for an environment: the env
ConfigMap, the per-env control-token Secret, the env-tier LoadBalancer Service, the per-port
HTTPS-offload front Services ([https-offload.md](https-offload.md)), the env Pod, and the per-env exec
RBAC trio ([exec-rbac.md](exec-rbac.md)). Secrets and kubeconfig projection are in
[secrets-and-kubeconfig.md](secrets-and-kubeconfig.md).

**Composing is not pure, and that is the one thing to know before calling it anywhere new.**
`compose()`'s first statement resolves the admissible secret names by reading the **live catalog
Secret** (`SecretCatalog.names`, one `get_secret` per resolution) and raises `CatalogUnavailable`
when that Secret cannot be read or omits one of the controller's own `REQUIRED_CATALOG_KEYS` — so a
composition needs a reachable API server and can fail for reasons its arguments do not describe.
That read is the module's only I/O and belongs on the **bring-up and sync paths only**. An
environment's *projection* is assembled by `store.EnvironmentBuilder` from stored metadata plus the
live cache — it holds no k8s client and resolves no catalog — and it must stay that way: a catalog
read on the read path would make every env card fail whenever ESO hiccups. Why the guard sits at
`compose()`'s head rather than deeper, and what each seam does with the refusal, are in
[admission.md](../lifecycle/admission.md).

## The env ConfigMap is the worker input contract

The ConfigMap holds the worker's mounted `env.json` (`WorkerEnvConfig`, D003) — env-id, cwd, the
repo directories (`repoDirs` — the primary repo's dir name then each extra's path, in clone order;
the worker's launch-cwd candidate source), github level, the code-tunnel config, the env-level
preamble `instructions`, the per-service/per-tool `instructionSections`, packages, the setup
commands, the effective kube-write grants, and the control port. The primary `repoDirs` entry
derives from the same single source the controller actually clones into (`repo_dir_name`), so it can
never drift from the on-disk checkout. This is the declarative half of the controller→worker
contract; the HTTP control API is the other half.

The **code-tunnel block is composed on every env** — there is no profile gate on it (D161), which
makes it symmetric with `claudeCode`, which never had one. Only its `autoStart` is resolved
(`manifest.codeTunnel.autoStart` when the manifest sets one, else the profile's). `codeTunnel` stays
**optional** in `WorkerEnvConfig` — that is the shape the worker's `409 capability-unavailable`
answer still exists for — the controller simply never composes an env without it.

The **CLAUDE.md instruction projection** (D147) surfaces free-text guidance into the env pod's
container-local CLAUDE.md so the agent knows what its environment can do. Two feeds: `preamble.instructions`
is the env-level blurb (verbatim from `manifest.preamble.instructions` — it replaces the retired
`preamble.facts`); `instructionSections` is one `{name, instructions}` block per **in-use** service/tool
whose resolved `instructions` is non-empty. Service and toolchain text is sourced from the SHARED
catalog (`ServiceConfig.instructions` / `ToolchainConfig.instructions`) — the same blurb renders in
every env that uses that catalog entry — while an inline `ManifestTool` carries its own text. The
order is pinned and load-bearing (the worker's CLAUDE.md render/goldens depend on it): **services in
manifest order, then tools in `tools` declaration order** (inline tools and toolchain selectors
interleaved exactly as authored; a selector dropped for naming no catalog toolchain leaves no gap and
shifts nothing). Empty (`""`) instructions contribute no section, and the
whole projection stays out of the restart fingerprint (a text change re-renders CLAUDE.md but does
not re-constitute the pod). The catalog's sibling **`description`** field (D183, operator-facing) is
**not** projected here — the composer reads only `.instructions`; see
[config-model.md](../config/config-model.md).

The worker reads these same two feeds back off the mounted env.json for **`kc env describe`** (D186),
which joins them with the env self-read (`GET /environments/{envId}`) to give the agent a full
per-env rundown; the projection order above is what that command lists them in.

The same ConfigMap carries a **second data key** `tool-activation.json` (D117/D144) — a sibling
raw-JSON file, deliberately **not** a `WorkerEnvConfig` field, so it stays off the Go-codegen closure
and the CI contracts drift gate. It is the per-tool activation map the worker's `cexec` reads, keyed
by the exact k8s container name (`cexec` targets an inline tool by `.name`, a toolchain by its
selector `.use`). Its per-tool value is an **object** `{shell, skipParityChecks, activationWrapper?}`
written for **every** inline tool / selected toolchain (not just wrapper-declaring ones): `shell` +
`skipParityChecks` are **always** present (the run properties, defaulting to `bash` / `false`), and
`activationWrapper` appears **only** when the tool declares a wrapper (omitted entirely otherwise —
never `null`, never `[]`). The key is **always present** and is `{}` when composition emits no tool
sidecar at all — a manifest declaring no `tools`, or one whose every entry is a selector dropped for
naming no catalog toolchain. It is mounted (with `env.json`) at `/etc/kubecoder`, and the dev container carries
`KUBECODER_TOOL_ACTIVATION_JSON=/etc/kubecoder/tool-activation.json` (a plain value var paralleling
`KUBECODER_ENV_JSON`) pointing at it. The `shell`/`skipParityChecks` run properties and the isolated
`/work`-only build-tool shape that reuses this channel are in
[build-toolchains.md](build-toolchains.md) (D144).

## The Pod

The dev container is the profile's raw Kubernetes container spec (D030) with the controller filling in
`args` (`/opt/kubecoder/bin/worker` — the worker daemon launched from the worker ImageVolume by
invoking the binary as `worker`, with no `serve` argument; the worker keys on `basename(argv[0])`),
`env`, `ports` (the control port + the manifest's app ports), a `/readyz` readiness probe on the
control port, and volume mounts. It runs as the configured home uid
(`runAsUser`/`runAsGroup`/`fsGroup`), with the storage + performance node affinity and the performance
toleration stamped on ([node-placement](../../../docs/platform/node-placement.md), D050). The dev
container's `env` includes `HOME`, the projected `TZ`, a `PATH` that leads with `/opt/kubecoder/bin`
(so `worker`, its baked-in `cexec` symlink, and the `kc` user-CLI symlink all resolve), the
downward-API `POD_NAME` (so `cexec` knows which pod to exec into), the env id and
control-port/work-root pointers, and the VS Code tunnel data-dir vars.

### Plain `env` at two levels, merged onto the dev container (D167)

On top of that platform block the dev container carries the operator's and the repo author's own
non-secret variables, from two levels: the profile's setup-wide `env`
([config-model.md](../config/config-model.md)) and the manifest's per-project `env` (D038). Both are
`{name, value}` only — no `valueFrom` at either level.

The symmetry with `manifest.secrets` — a fifth `controllerConfig` catalog the manifest opts into by
name — was considered and **rejected on principle**, not overlooked. A catalog exists to allowlist
names against a **second store**: `secretCatalog` names what the controller admits (a `secrets`
value absent from it is refused by `validate_catalog_names`), while ESO's materialized leaf is what
actually exists, and nothing cross-checks the two. An `env` block has no second store — it **is**
the truth, written where it is declared — so the asymmetry between the secret and non-secret paths
is deliberate. An opt-in-by-name indirection layer here would buy no safety and reintroduce exactly
that drift.

The merge is **by name**: the profile's entries first, the manifest's replacing any name declared at
both levels, and names present at only one level unioned in. Both inputs are already duplicate-free
(the manifest by its own parse-time validator, the profile by the startup guard), so the merge needs
no duplicate policy beyond that precedence.

Because a platform-owned name is refused at **both** levels, a user entry can never collide with a
platform entry, so the projection is a plain concatenation — no defensive filtering and no ordering
trick. That property is exactly what breaks if either validation is ever weakened. The one ordering
choice that *is* deliberate: the merged set is inserted **above** the `manifest.secrets` catalog
refs, because an author may legally name the same variable in both `env` and `secrets` (neither is
platform-owned and no rule forbids it), which puts both entries in the list — so this order leaves
the `secretKeyRef` entry last rather than a plain value.

The merged set reaches the **dev container only**. Service, toolchain and inline-tool sidecars are
deliberately excluded: a catalog entry already carries its own raw `container.env`. Tools still see
the values, because the worker's `cexec` mirrors the dev container's environment into the sidecar it
execs into as an `export` prefix — but through its own denylist, which drops any name starting
`KUBERNETES_` or containing `_SERVICE_` or `_PORT` (plus the shell-bookkeeping and toolchain-poisoner
names it curates). So a variable named like those reaches the dev container and no tool. That filter
is pre-existing `cexec` behaviour, unchanged by this surface.

`PodComposer._dev_env` is the single site that builds this list, and every platform name in it is a
literal there. That matters beyond tidiness: `kubecoder-contracts` defines the reserved-name set
both levels validate against but **cannot import the controller** to check it, so the tie is enforced
from this side — a controller test composes real dev containers and asserts every emitted name is
either covered by the reserved rule or one of the names its own fixture declared. A platform
variable added here without being reserved fails that suite rather than becoming shadowable.

A change to the merged set is a **restart trigger** — environment variables are baked into the pod
spec, so a running pod cannot absorb one in place. The `env` restart-delta class and what moves it
are described in [sync.md](../lifecycle/sync.md).

The **worker** is delivered as a read-only Kubernetes **ImageVolume** mounting the worker ship image's
root at `/opt/kubecoder` (D121, mirroring the local-home `.local` ImageVolume below — explicit
`pullPolicy: Always`, `readOnly: true`, no `subPath`). The image carries `bin/worker` (the daemon, launched by
invoking the binary as `worker`), `bin/cexec`, the `kc` user-CLI symlink, and `share/extension.vsix`.
This refines D079 (the `cexec` symlink is baked into the image now, not staged
by an init container) and D095 (the VS Code session-restore extension is an image file referenced
read-only, not Go-embedded). Nothing is staged or written at runtime — there is no `worker`-staging
init container.

The dev container also hostPath-mounts the env's **worker-private state** dir `state/` at
`/var/lib/kubecoder-worker` (D099, writable, no `subPath`) — the worker resolves its durable state
(the session registry `runtime-state.json`) there; the controller provisions and chowns the dir but
never reads its contents (see [storage-and-metadata.md](../state/storage-and-metadata.md)).

The dev container additionally carries a **per-pod ephemeral `emptyDir` at `/etc/claude-code`** (D137,
writable, no `subPath`, dev-container-only), where the worker renders the per-env Claude preamble as
Claude Code's system-level memory (`/etc/claude-code/CLAUDE.md`). It is a standalone `emptyDir` +
fixed-literal mount mirroring the `/run/kubecoder` worker-scratch mount — the path is outside `$HOME`,
so it is **not** routed through the home-overlay machinery below. Being a per-pod `emptyDir` makes it
unshared and re-created empty every start, so the preamble never leaks between environments; `/etc` is
root-owned and the container runs non-root, so the writable mount (group-writable via the pod's
`fsGroup` = env uid, so no image change or chmod is needed) is what lets the worker render there. Only
the dev container mounts it — Claude runs only there, so no tool or service sidecar gets it. See
[shared home](../../../docs/platform/shared-home.md) for why the preamble moved out of the shared home.

Every per-env hostPath (`work`, `state`, the `home/<dir>` overlays, the `sidecars/<subfolder>` data
mounts) resolves under the env's **nested** node-side root `<zfsHostPath>/<slug>/envs/<hash>` (D122) —
the same single `layout.env_rel_path` derivation storage provisions with, so the mounted and
provisioned dirs cannot drift. The env-id is unchanged; only the on-disk path nests (see
[storage-and-metadata.md](../state/storage-and-metadata.md)).

### Shared-repo overmounts (D122)

A manifest extra-repo marked `shared: true` is cloned once per project at
`<zfsHostPath>/<slug>/repos/<repo-slug>` (a sibling of `envs/`, **not** under this env's `work/`) and
hostPath-mounted into the **dev container** at `/work/<path>` — an **overmount** on top of the per-env
`work` volume — so every env of the project shares one working tree. The volume is named
`sharedrepo-<repo-slug>` (deliberately **not** a `shared-` prefix, which would false-match the
`shared-tmp` runtime volume); `<repo-slug>` is the single `gitclient.repo_slug` derivation the clone
side also uses, so the mount source is exactly the folder the controller populated. The clone is
fully populated (cloned + chowned + `gc.auto=0`) before the pod that mounts it starts (bring-up clones
all extras before `create_pod`). An ordinary (non-shared) extra is unchanged — it clones in place
under `work/<path>` and gets no overmount. The clone/GC/dead-weight model is in
[storage-and-metadata.md](../state/storage-and-metadata.md).

Because a shared repo changes the pod's **mount set**, an add/remove/toggle is **restart-required**:
the composer stamps the sorted `"<mount path>=<repo-slug>"` pairs on a controller-internal pod
annotation (`kubecoder.local/shared-repos`), and the restart fingerprint reads it as a `shared_repos`
member (an ordinary extra-repo change still yields no delta — see [sync.md](../lifecycle/sync.md)).
This annotation is written into the **same** merged `annotations` dict as the `tool-sidecars` key
(each key inserted only when non-empty), so an env carrying both a tool sidecar and a shared repo
keeps both keys — neither clobbers the other, which would otherwise corrupt the tools classification.

The init containers run in order: the catalog **service sidecars** (D029, native `restartPolicy:
Always`), the manifest **tool sidecars** (D078 — both inline tools and selected catalog toolchains,
see below), and a **home-seed** init.

The pod sets `shareProcessNamespace: true` (D117), so every container shares one PID namespace — a
`cexec` session in a tool sidecar sees and can signal the dev container's processes and vice-versa,
matching a single-machine dev box. This retires the tool-sidecar process isolation D031 gave catalog
containers, deliberately, for the tool sidecars that are now composed to look like the dev container
(see [Tool-container parity](#tool-container-parity-d117)). `enableServiceLinks` is untouched by this
(slice 040 owns it, above).

### The deployment stamp (D156)

Every composed env pod carries a **third** controller-internal pod annotation,
`kubecoder.local/deployment-id`: the deployment id of the controller that composed it
(`Settings.deployment_id` — the chart's per-render `deployment` annotation, reaching the controller by
Downward API; [config-model.md](../config/config-model.md)). Like the other two it is **not** a wire
contract; unlike them it is **unconditional** — every env pod, always (the id is never empty, so there
is no "omit when blank" case), and it joins the same single merged `annotations` dict, so no key
clobbers another. The value is opaque: stamped verbatim, compared, never parsed. The composer takes it
at **construction** (a per-process constant, like the namespace and the catalog Secret name) — a
*required* parameter, so no composition root can ship an unstamped pod by omission.

It goes on the **pod** only — not through `_meta`, which every per-env object shares — because the pod
is the only object anything reads it back off. The read-back is `LivePod.deployment_id`, lifted by
`live_pod_from_obj` from the running pod's annotations and kept fresh by the watch for free
([watch.md](../state/watch.md)); a pod composed before this existed carries no stamp and reads back as
`None` — distinguishable from *another* deployment's id, which the boot roll's log line needs.

The stamp is deliberately **not** a restart-fingerprint member ([sync.md](../lifecycle/sync.md)) and is
**not** a manifest-shaped property of the env: after a deploy every running env's pod carries the
*previous* id while the composer emits the current one, so were it a member, every safe-sync would 409
`restart_required` and every full-sync would restart twice, for every env, until it was rolled. `/sync`
must never act on it — the only consumer is the controller's boot pass, which restarts every env whose
running pod's stamp differs from the controller's own.

## Pod-level hygiene: service links off, memory requests zeroed at composition

The env Pod sets `enableServiceLinks: false` (D105) so the kubelet does **not** auto-inject
Docker-link-style env vars (`<SVCNAME>_SERVICE_HOST`, `<SVCNAME>_PORT`, `<SVCNAME>_PORT_8080_TCP*`)
for in-namespace Services. Nothing in KubeCoder reads those — the parts talk over REST via DNS — so
they are pure clutter that also collides visually with the real `KUBECODER_*` config. The flag is
**pod-level**, so the one setting covers the dev container and every service/tool sidecar. The same
flag is set on the chart-deployed controller and bot pods (in the chart templates), so it holds for
every KubeCoder pod.

The env Pod also sets `automountServiceAccountToken: false` (D136), so the kubelet injects the
per-env ServiceAccount token into **no** container. Left auto-mounted it lands in every container,
and the per-env Role grants `create pods/exec` on the pod ([exec-rbac.md](exec-rbac.md)) — so a token
in a service/tool/kaniko/Samba sidecar would let a compromised sidecar exec into the dev container
and read the secrets the composition withholds from it. Instead the in-cluster credential reaches the
**dev container alone**: a projected volume with three sources — the kubelet-issued
`serviceAccountToken` (auto-rotated; no `expirationSeconds` override, default audience), the cluster
root-CA ConfigMap (`kube-root-ca.crt`, key `ca.crt`), and `metadata.namespace` via the downward API —
mounted read-only at the standard service-account path
`/var/run/secrets/kubernetes.io/serviceaccount`, landing the files `token`, `ca.crt`, and `namespace`
the dev container's `cexec` reads (`rest.InClusterConfig()` plus the explicit namespace-file read).
Exactly one container mounts it; the pod keeps its per-env identity through `serviceAccountName`, and
only the *delivery* of the credential narrows. No `defaultMode` is set — the projected default is
world-readable and the pod `fsGroup` (= the env uid) also group-owns the files, so the non-root dev
container reads all three.

Per-node capacity is governed **solely** by the environment **count** cap
([admission.md](../lifecycle/admission.md), D023/D066), so composed pods must not let memory
**requests** gate scheduling. The composer therefore writes `requests.memory: "0"` itself (D124), as a
single post-pass (`_zero_memory_request`) over the assembled `initContainers` + `containers` — the one
seam all six container builders converge on, so no builder can ship a request-booking container by
omission. The rule: a composed container that declares `resources.limits.memory` and **no** explicit
`resources.requests.memory` gets a 0 memory request. Limits are retained, so per-container usage stays
capped; only the scheduler-facing request is zeroed.

Three properties bound it. It is **memory-only** — no other resource key ever gains a request (a
composer-injected cpu request would churn a false restart-needed delta on every running env, since the
dev container's fingerprint member compares every non-memory key in *both* sections). It **never
overwrites an explicit request** — an author's `requests.memory`, including an explicit `"0"`, always
wins; a container with no memory limit, or no `resources` block at all (the two run-to-completion
inits), is left alone, since Kubernetes defaults a request only *from* a limit. And it is
**copy-on-write**: the builders shallow-copy their containers, so a composed `resources` block is still
the object living in the `ControllerConfig` (shared by every env and all four bring-up threads) — the
pass replaces it rather than mutating it, or the config would gain an explicit request and every later
compose would quietly stop zeroing.

**Composition is the only place this can be done.** The API server's defaulting pass mirrors `limits`
→ `requests` *before* admission plugins run, so a namespace `LimitRange` carrying
`defaultRequest.memory: "0"` finds the request already set and skips the container: it can never zero a
container that declares a limit. Until this landed, every composed container therefore booked its full
limit as a scheduling request (#209) — a full-toolchain env pod booking many times what its `dev`
container suggests. The result of the fix is a **deliberate overcommit**: limits cap what a container
may *use*, while the scheduler sees a 0 request, so the env **count** cap is the only scheduling gate.
The accepted tail risk (node-level OOM if envs run near their limits at once) and the deferred
honest-requests work are in [admission.md](../lifecycle/admission.md).

A consequence the restart fingerprint must respect: an env pod that started *before* this change
carries `requests == limits` (the API server's mirrored default) while a freshly composed candidate
carries `requests.memory: "0"`. Requests participate in **no** fingerprint member — the dev container's
resources member skips `memory` in both `limits` and `requests`, and the tool-sidecar member compares
**limits only** — so the difference churns no false restart-needed delta ([sync.md](../lifecycle/sync.md)).

## The shared home and its overlays

The env home is the single shared ZFS home mounted at `/home/<user>` on every env pod
([shared-home](../../../docs/platform/shared-home.md), D061), split into three tiers the composer
layers as overlays (D096):

- **Shared** — the ZFS home itself; anything not overlaid resolves here (`~/.claude`, `~/.claude.json`,
  `.vscode-cli-shared`, the git identity/credentials — kept shared by intent). The three shell dotfiles
  (`.bashrc`/`.profile`/`.bash_logout`) are seeded from the image into the shared home at start, **once
  if absent** — the home-seed init copies each only when the shared home does not already have it, so a
  user-edited dotfile is never clobbered (D116; Kubernetes can't mount-overlay a single file). `.npmrc`
  is not seeded (the dev image bakes none).
- **Per-pod** — `.local` is a Kubernetes **ImageVolume** mounting the local-home image's root at
  `$HOME/.local` (the kubelet distributes it, where `.local/bin/claude` lives — D075), not seeded. No
  home overlay is a per-pod `emptyDir` any more (`HOME_OVERLAY_DIRS` is empty — D116), and the
  home-seed init copies no overlay.
- **Per-env persistent** (`hostPath`) — the system list `.cache`/`.vscode-cli-servers`/
  `.vscode-server`/`.vscode-remote-containers`/`.vscode-cli-data` unioned-and-deduplicated
  with the manifest's `homeOverlays` **and the `home_overlays` of every toolchain that is both selected
  and present in the catalog** (D115), each backed by a
  durable per-env dir at `home/<dir>` (under the nested env root), mounted at `$HOME/<dir>`, starting
  empty and surviving a restart. The dedup is by exact dirname, in order system → manifest → toolchain.
  The same list (`persistent_overlay_dirs`) drives both the pod volumes/mounts and the host-side
  mkdir+chown (`storage.ensure_env`), so they can't drift. `.cache` lives here, and
  `.vscode-cli-data` too (D088 — the VS Code CLI's data dir, `VSCODE_CLI_DATA_DIR`; persisting it
  per-env means its `code_tunnel.json` tunnel identity survives the pod, and being rooted at the
  per-env root two concurrent envs keep distinct tunnel ids). An overlay entry (manifest or toolchain)
  is rejected (`ManifestInvalid` → sync `422` / create `environment.error`) if a different-dotting entry
  derives the same `home-<dir>` volume (a manifest-vs-toolchain collision names both sources), if it
  collides with a non-persistent tier (`.local`), or if it derives an invalid DNS-1123 volume name; an
  exact-dirname repeat across sources — including a verbatim system-list dir like `.vscode-cli-data` —
  is a silent dedup (one volume each). A dropped toolchain
  contributes no entry, so none of those rejections can be reached through one.

## Sidecars

Catalog **service sidecars** are raw Kubernetes container specs from the config (D029); an enabled
service with a `dataPath` hostPath-mounts its env subfolder (at `sidecars/<subfolder>` under the
nested env root — the in-container `dataPath` is unchanged, D096) so its data survives a restart, and the catalog
ships Postgres/OpenSearch/MinIO/RabbitMQ with per-env persistence via `dataPath` (D065 — the catalog
*shape* is [config-model.md](../config/config-model.md)). Service sidecars get **none** of the
tool-container parity below — no home overlays, no `HOME`, no `KUBECODER_*` platform block, no shared
`/tmp` or `/run/user`, no `.local`, no `/dev/shm`; only `shareProcessNamespace` is pod-wide. Manifest **tool sidecars** (D078)
are native sidecars named by the tool name, inheriting the pod-level uid; their keep-alive defaults and
required memory limit are enforced at the contract layer and pass through verbatim. The composer
rejects a tool name that collides with a controller-emitted container name, and rejects colliding
emitted Service port names (the `tcp/udp` split and `<service>-<port>` names the manifest schema can't
see).

A `tools` entry may also be a `{use: <name>}` **toolchain selector** (D115) instead of an inline tool.
A selected catalog toolchain composes like a service sidecar — copy the catalog's raw `container` dict,
overwrite `name` with the catalog name, set `restartPolicy: Always` — but it injects no `cat`/`tty`
default (the raw dict carries the explicit keep-alive command). Everything that iterates `tools` by
name — the reserved-name check, the `tool-sidecars` annotation the restart fingerprint reads, the
sidecar emission — operates over the **effective** name (a selector's `use`), mirroring how the service
paths treat a selector; a toolchain's `expose` ports reach the env Service as `<toolchain>-<port>`
exactly as a service's do (same collision check).

A selector naming a toolchain **absent from the catalog is dropped**, not refused
([admission.md](../lifecycle/admission.md)) — and dropped means every one of those walks is filtered,
so it emits no sidecar, contributes no effective name to the annotation or the reserved-name check,
and yields no ports, volumes, overlays, activation entry or instruction section. The annotation's emit
gate reads the composed list too, so a manifest whose only entry is a dropped selector omits the
annotation rather than announcing a sidecar the pod does not carry. The composition it reduces to is
byte-for-byte the one the same manifest without that entry produces.

### Every config-image container declares `imagePullPolicy: Always`

Each container whose image comes from `controllerConfig` carries an explicit `imagePullPolicy:
Always` — the service and toolchain sidecars, the dev container, the home-seed init that runs the dev
image, the samba sidecar, and an isolated build tool's busybox share-init. Most get it from the raw
`container`/`mainContainer` dict, where the chart's `controllerConfig` declares it and the composer
copies it through wholesale — no controller code is involved for those. The three that
build their container dict **from scratch** — `_home_seed_init`, `_samba_sidecar` and
`_busybox_share_init` — declare it themselves from `CONFIG_IMAGE_PULL_POLICY`, because no raw dict
reaches them (`busyboxShareImage` and `samba.image` are bare string config fields, and the home-seed
copies only `image` out of the profile).

This is D145's **interim** measure, adopted while the catalog images still float on mutable tags, and
it is removed when version pinning lands — **D145**, as amended by slice 100, carries the grounds, the
sunset and the removal checklist, and is not restated here. The policy is stated even
where the kubelet's default for a `:latest` reference already yields `Always`, so that the sunset's
sites are greppable rather than half-invisible.

One carve-out, plus the two ImageVolumes on a different API surface:

- **Author-supplied inline manifest tool images** get no policy. D145 scopes them out (they are used
  as the repo author specifies) and `ManifestTool` is `extra="forbid"` with no such field.
- **The two ImageVolumes** (`images.worker`, `images.localHome`) carry an explicit `pullPolicy:
  Always` too, but declared as a field of the volume's `ImageVolumeSource` — a different API surface
  from a container's `imagePullPolicy`. Slice 011 originally left them reference-only because both
  floated on the literal `:latest`, whose kubelet default already yields `Always`; the HelmCharts
  dev/prd split moved the worker to `dev-latest`/`prd-latest`, which the implicit-`Always` rule does
  not match, so the volumes silently resolved `IfNotPresent` and never re-pulled a cached tag on the
  single shared node — worker fixes stayed invisible (card 304). Setting `pullPolicy: Always`
  explicitly folds both into slice-100's interim set, riding the same sunset.

The policy is **not** in the restart fingerprint (neither the profile member nor `_tool_content`
reads it), so declaring it restarts nothing — it takes effect on the next pod recreate.

## Tool-container parity (D117)

A tool sidecar — inline `ManifestTool` **or** `{use:}` toolchain — is composed to look like the dev
container, so a `cexec <tool>` (or a bare `kubectl exec`) into it resolves the same identity, `HOME`,
home contents, and `/tmp` + runtime-socket namespace, differing only by which binaries the image ships.
The inline-tool and toolchain paths compose the **same** parity mount stack (one shared helper), on top
of the `/work` they already share:

- **The full home stack.** The exact same mounts the dev container carries: the shared `home` base, the
  `.local` ImageVolume, every per-env persistent overlay (`persistent_overlay_dirs`, which includes
  `.vscode-cli-data`), and the read-only per-file kubeconfig subPath projections. Factored into
  one helper both roles consume, so the tool sidecar's home stack equals the dev container's by
  construction. This reverses slice 018/D078's exclusion (the tool used to mount only `work` + `home`)
  and D085's kubeconfig-only-on-dev scoping — the kubeconfig files are still projected **by reference**
  read-only from the ESO catalog ([secrets-and-kubeconfig.md](secrets-and-kubeconfig.md)), so a second
  read-only consumer changes nothing about the projection posture.
- **The worker-scratch `/run/kubecoder`, read-only.** The same per-pod `emptyDir` the dev container
  mounts writable (slice 052) is mounted read-only — `{name, mountPath, readOnly}`, no `subPath` —
  into every parity sidecar (slice 119), so the worker-maintained `/run/kubecoder/env-name` file
  (D113) is readable from a tool prompt or script. The dev container's worker stays the sole writer,
  and because both roles share the one `emptyDir`, a rename of a running env is live in-tool with no
  extra machinery. The absent-when-unset semantics carry over unchanged and uncoded: with no display
  name set the worker removes the file, and a reader falls back to the pod hostname (D113).
- **`HOME` + the platform block.** Every tool sidecar's env is prepended (`_tool_sidecar_env`) with
  the controller's authoritative set — the parity `HOME` and the `KUBECODER_*` [platform
  block](#the-platform-env-block-d181) — **merged** with any env the tool declares: a same-named
  author entry is dropped, so the controller's value always wins and there is no duplicate. `HOME` is
  the dev container's home (an author/toolchain `HOME` never wins). An inline tool's `ManifestToolEnv`
  entries are re-emitted as `{name, value}`; a toolchain's raw `container.env` entries pass through
  verbatim (any out-of-block `valueFrom` preserved).
- **Shared `/tmp` + `/run/user/<uid>`.** Two plain `emptyDir`s (A5 — no mode, no init chmod, since every
  container runs as the home uid under `fsGroup`) mounted into the dev container **and** every tool
  sidecar at identical paths, so a unix socket / runtime path created in one is reachable from the
  other. Mounts only — no `TMPDIR`/`XDG_RUNTIME_DIR` env var. Service sidecars + init containers get
  neither.
- **Optional oversized `/dev/shm`.** When an inline tool or a toolchain declares `shmSize`, **that**
  sidecar mounts a `medium: Memory` `emptyDir` (a distinct `shm-<container>` pod volume) with the
  declared `sizeLimit` at `/dev/shm` (Chromium/Playwright outgrow the kubelet's 64 MB default); unset
  leaves the default. Per-declaring-sidecar — never shared with the dev container.

None of these are restart-fingerprint members — they are `volumeMounts`, pod-level fields, and a plain
dev env var — **except** the parity `HOME` on a tool sidecar, which is the controller's constant and is
therefore excluded from `_tool_content`'s tool-env comparison (A1) so a tool differing only by it never
churns a spurious `tools` delta on the next sync ([sync.md](../lifecycle/sync.md)); author-supplied
`tool.env` still fingerprints. The new fixed volume names (`shared-tmp`, `run-user`) and the
`shm-<container>` names are disjoint from every other pod volume (`home-*`, `svc-*`, the base names) by
construction, so no admission guard is needed.

A catalog toolchain that declares both `buildScript` and `busyboxShareImage` is an **isolated build
tool** (D144): it composes a root `/work`-only kaniko shape **instead of** this parity stack — none
of the home stack, `HOME`, the `KUBECODER_*` platform block, the read-only `/run/kubecoder`, shared
`/tmp`//run/user, kubeconfig, catalog secret, or `/dev/shm`. See
[build-toolchains.md](build-toolchains.md).

### The platform env block (D181)

Alongside the parity `HOME`, `_tool_sidecar_env` prepends a **seven-member `KUBECODER_*` platform
block** to every tool sidecar — inline `ManifestTool` and `{use:}` toolchain alike — so a container
reached by `cexec`, a bare `kubectl exec`, or its own entrypoint holds the same control-plane identity
the dev container does: kubelet-set, never smuggled in through a shell. Its members and their sources:

- four **plain vars** carrying the dev container's values (`_dev_env`): `KUBECODER_ENVIRONMENT_ID`,
  `KUBECODER_CONTROL_PORT`, `KUBECODER_WORK_ROOT`, `KUBECODER_CONTROLLER_URL`;
- `KUBECODER_TOOL_NAME` — the sidecar's **own container name** (the tool name, D078; it has no
  dev-container counterpart);
- two **`secretKeyRef`s** — `KUBECODER_CONTROL_TOKEN` and `KUBECODER_ENV_TOKEN`, the same refs to the
  per-env control Secret the dev container gets. The **kubelet** resolves them in-pod, so no token
  value is copied into a ConfigMap or the pod spec and the pod's ServiceAccount gains no RBAC.

Each member **overrides** an author-declared var of the same name — the same drop the parity `HOME`
uses — and the override is **total**: every member is emitted unconditionally, so the set the composer
drops from the tool's declared env always equals the set it emits. An author `tool.env` entry named
like a block member can therefore never survive into the pod spec through a member that is only
sometimes present.

Three of the dev container's `KUBECODER_*` vars are deliberately **left out**:

- `KUBECODER_ENV_JSON` and `KUBECODER_TOOL_ACTIVATION_JSON` point into `/etc/kubecoder`, which a tool
  sidecar does not mount — dev-container plumbing, not platform identity;
- `KUBECODER_ENVIRONMENT_NAME` is **stale by construction** on a tool sidecar. The live display name
  is not this bootstrap var but the worker-maintained `/run/kubecoder/env-name` file (D113), which a
  rename of a running env updates without a restart ([operations.md](../lifecycle/operations.md)) and
  which every parity sidecar mounts read-only (slice 119, above). No worker runs in the sidecar to
  refresh a var, so projecting it would put a knowingly-wrong value right next to the live file — a
  tool that needs the live name reads the file, not the var.

**The block is fingerprinted, and that is load-bearing.** Unlike the parity `HOME` (excluded above as
a deployment-wide constant), the block is **not** excluded from `_tool_content`'s tool-env comparison,
for two reasons. First, no member changes without a change that already warrants a restart, so the
block carries no spurious signal: `KUBECODER_ENVIRONMENT_ID` is immutable for the env's life,
`KUBECODER_TOOL_NAME` changes only when the tool itself does (already a `tools` delta),
`KUBECODER_WORK_ROOT`/`KUBECODER_CONTROL_PORT` are deployment constants, and each `secretKeyRef`
fingerprints as `(name, None)` (a ref carries no `value`). Second, its presence in the fingerprint
**is** the migration mechanism: a running pod whose spec predates the block trips a `tools` delta,
`safe_sync` reports `restart_required` ([sync.md](../lifecycle/sync.md)), and the restart installs the
block — an existing env picks it up that way, with no separate migration path. (A controller
*rollback* is the reverse case and does **not** self-heal — a documented residual,
[deploy-operations.md](../../../docs/operations/deploy-operations.md).)

**One member is not a constant.** `KUBECODER_CONTROLLER_URL` is config-derived (`internal_base_url`, a
required field). Because the block is fingerprinted, changing `internalBaseUrl` now produces a `tools`
delta on **every env that declares a tool** — a restart trigger that does not otherwise exist. This is
correct (a tool sidecar holding a stale controller URL should restart) and it does **not** roll the
fleet: the delta surfaces as `restart_required` on the env's next sync — `safe_sync` 409s rather than
acting, and only a `full_sync` restarts — never as an automatic mass restart. An operator changing
`internalBaseUrl` should meet this here, not in the field.

**The pod-internal trust boundary this draws.** The control token and the platform identity reach the
**dev container** and **tool sidecars** natively — kubelet-set, so nothing running in a container can
spoof them — while **service sidecars** and the **isolated build tool** receive no `KUBECODER_*` from
the controller and are forwarded none by the worker's `cexec`, which drops the whole `KUBECODER_*`
prefix from its env mirror. This **narrows** the boundary: before slice 088 that mirror handed the
control token to any container `cexec` could exec into, service sidecars included. This is the
sidecar-env half of the pod-internal trust model; the mirror's half is in
[cexec.md](../../../worker/docs/cexec.md), and the whole model has its root topic in
[pod-internal-trust.md](../../../docs/platform/pod-internal-trust.md) (D136).
