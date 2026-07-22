# Build toolchains (D144)

A catalog toolchain (`ToolchainConfig`, [config-model.md](../config/config-model.md)) normally
composes into a **tool-container-parity** sidecar ([Tool-container parity in
pod-composition.md](pod-composition.md#tool-container-parity-d117), D117): a copy of the dev
container's identity, `HOME`, home stack, and `/tmp` + runtime-socket namespace, so a `cexec <tool>`
into it looks like the dev box. That parity is right for an interactive toolchain a developer works
*in* (esp-idf, a language SDK). It is wrong for a **root, non-interactive build tool** — kaniko —
that only needs the repo tree and a build script. Slice 073 adds two coupled capabilities: a pair of
operator-curated **run properties** delivered to `cexec`, and an **isolated `/work`-only build-tool
composition** that replaces the D117 parity shape.

## Run properties: `shell` + `skipParityChecks`

Two optional `ToolchainConfig` fields carry per-toolchain run behaviour to the worker's `cexec`:

- **`shell`** (`str`, default `"bash"`) — the login shell `cexec` runs the remote command under. A
  general dev toolchain runs under `bash -lc`; a near-scratch build image (kaniko:debug carries only
  a static busybox) has no `bash`, so its catalog entry sets `shell: sh`.
- **`skipParityChecks`** (`bool`, default `false`) — when set, `cexec` omits its advisory
  passwd/HOME parity warnings for this tool. A busybox base ships no `getent`/passwd entry, so the
  warning ("I have no name!") is a false alarm; the flag silences it. It grants no capability.

Both are **catalog-only** (on `ToolchainConfig`, never on the repo-manifest `ToolchainSelector` — a
repo just writes `{use: kaniko}`), and a blank/whitespace-only `shell` refuses controller startup
(the fail-loud posture of the `shmSize`/`activationWrapper`/memory guards). They reach `cexec` on the
existing off-wire **tool-activation channel** (below), not the wire contract — no
`kubecoder-contracts` change, no Go regeneration.

## The tool-activation channel is now a per-tool object

The env ConfigMap's `tool-activation.json` sibling key ([pod-composition.md](pod-composition.md), a
raw-JSON file off the Go-codegen closure) used to be a flat `{<container-name>: [<argv0>, …]}` map
with one entry per **wrapper-declaring** tool. It is now a per-tool **object**, written for **every**
tool/toolchain (inline `ManifestTool` keyed by `.name`, toolchain by selector `.use`):

```json
{ "shell": "<always emitted, default bash>",
  "skipParityChecks": "<always emitted, default false>",
  "activationWrapper": ["<argv; the key is OMITTED ENTIRELY when there is no wrapper>"] }
```

- `shell` + `skipParityChecks` are **always** present; `activationWrapper` appears **only** when the
  tool declares one (never `null`, never `[]`).
- An all-defaults tool serialises as exactly `{"shell":"bash","skipParityChecks":false}`.
- The whole map is `{}` **only** when the manifest declares no tools.

This is a **clean break** for all tools — the controller writes the object form for every tool and
the worker's `cexec` reads the object form for every tool; there is no dual-format shim and no
tombstone of the old array form. An inline tool has no catalog run properties, so it folds to the
defaults, and an existing bash toolchain's entry resolves to `{"shell":"bash","skipParityChecks":
false}` (plus its wrapper if it already declared one) — behaviour unchanged (RE-01).

## The isolated build-tool composition

A `ToolchainConfig` that declares **both** `buildScript` and `busyboxShareImage` is an **isolated
build tool**: the composer emits a `/work`-only kaniko shape **instead of** the D117 parity shape.
Declaring exactly one of the pair refuses startup (an incompletely-declared isolated tool). Both
fields are:

- **`buildScript`** (`str`, ConfigMap name) — the chart ConfigMap whose `build.sh` key is
  subPath-mounted read-only + executable at `/usr/local/bin/build.sh`.
- **`busyboxShareImage`** (`str`, image ref) — the image whose busybox is copied into the shared
  `/busybox` volume. It is a general upstream base image (`busybox:musl`), referenced upstream,
  never via `registry:5000`.

Everything below is **gated on the toolchain being selected** by the manifest **and present in the
catalog** — a deployment/manifest that does not select it is byte-for-byte unaffected, and so is one
that selects a name the catalog does not hold (the selector is dropped with a warning,
[admission.md](../lifecycle/admission.md)). The two cases reduce to the same composition.

### The kaniko sidecar

Composed from the raw catalog `container` dict exactly as the parity path's shallow copy
(image/command/args/`env`/`resources`/`securityContext` pass through **verbatim**), then diverging
from parity:

- **Root** comes from the raw container's `securityContext.runAsUser: 0` (chart-supplied) — the
  pods/exec API cannot set a uid, so the composer invents **no** uid field; the raw
  `securityContext` overrides the pod-level env uid, the same mechanism samba and home-seed rely on.
- **Mounts are exactly three**: `/work`, the busybox share read-only at `/busybox`, and the
  `build.sh` ConfigMap subPath read-only at `/usr/local/bin/build.sh`. **None** of the parity stack
  — no home stack, no shared `/tmp`//run/user, no kubeconfig, no catalog secret, and **no `/dev/shm`**
  even if `shmSize` were set. This mirrors samba's "mounts ONLY {work, config}" `/work`-only
  confinement ([samba-work-share.md](../../../docs/platform/samba-work-share.md)); a root
  compromise is structurally confined to `/work`.
- **`env` is untouched** — the catalog env passes through verbatim with **no** controller `HOME` and
  **no** `KUBECODER_*` platform block, unlike the parity path's `_tool_sidecar_env`, which prepends
  both ([pod-composition.md](pod-composition.md#the-platform-env-block-d181)). `PATH` is
  **catalog-supplied** (`/usr/local/bin:/kaniko:/busybox`) and passes through on the raw-dict copy;
  the controller does **not** synthesize it.
- **The isolated path drops any raw-declared `volumeMounts`** on the catalog container. The parity
  path prepends them to the parity stack; the isolated path sets `volumeMounts` to exactly the three
  above, so a catalog-declared mount is **silently ignored** — the strict `/work`-only isolation is
  the intended property, and the chart entry declares none (the samba precedent).
- **`workingDir` is fixed to `/work`** — a durable, always-mounted path — *overriding* any
  `workingDir` the catalog container declared (a deterministic override on the isolated path, not the
  parity path's conditional passthrough). Without it the sidecar inherits the kaniko image's
  `WORKDIR /workspace`, which lives on the **ephemeral root filesystem**. The first build's kaniko
  `--cleanup` deletes that root fs (including `/workspace`), and because the pods/exec API `chdir`s
  into the container's configured `workingDir` **before** running anything, every subsequent
  `cexec kaniko` then fails at the OCI-runtime level (`chdir to cwd ("/workspace") … no such file or
  directory`, exit 125). Anchoring the cwd on `/work` — one of the three mounts, a non-root mount
  kaniko's `--cleanup` leaves intact — keeps the exec default cwd alive across repeated builds in the
  same pod. This mirrors the operator's proven Jenkins kaniko pod-template, whose kaniko container
  sets `workingDir` on a mounted workspace volume for the same reason.

It is a keep-alive native sidecar (`restartPolicy: Always`, an explicit `sleep infinity` command);
its `resources.limits.memory` + explicit `command` are enforced by the existing startup memory guard,
which the isolated container stays in (unchanged).

### The busybox share-init + the shared volume

A run-to-completion **init container** named `<use>-busybox-share`, mirroring the home-seed init's
root-`cp` shape, populates the shared `/busybox` before the pod is Ready:

- Runs the `busyboxShareImage` as root (`securityContext: {runAsUser: 0}`) so the copy preserves
  ownership.
- The copy recipe is `["sh", "-c", "cp -a /bin/* /busybox"]` (the glob needs a shell to expand;
  busybox's default shell is `sh`).
- It mounts the shared `busybox-<use>` **emptyDir** read-write at `/busybox`; the kaniko sidecar
  mounts the **same** emptyDir read-only at `/busybox`.
- It has **no** `restartPolicy` key — a run-to-completion init, **not** a native sidecar — so it
  finishes before Ready and a later `cexec kaniko` finds `/busybox` populated. The busybox survives
  kaniko's `--cleanup` because it is a mount (kaniko's `InitIgnoreList` ignores non-root mounts); the
  `readOnly` is belt-and-suspenders, not the mechanism.

The share-init is **not** added to the startup memory guard: like the home-seed init it is a
synthesized `cp` with no `resources` config surface, so there is nothing to guard. It is composed with
no `resources` block at all, so it declares neither a limit nor a request — the composer's
memory-request zeroing (D124, [pod-composition.md](pod-composition.md)) skips it, because Kubernetes
defaults a request only *from* a limit.

### The build-script ConfigMap volume

The chart delivers a ConfigMap named by `buildScript`; the composer adds it as a ConfigMap volume
`build-script-<use>` with `defaultMode: 0o755` (executable — the samba `SAMBA_CONFIG_MODE`
precedent), subPath-mounted read-only at `/usr/local/bin/build.sh` (ConfigMap key `build.sh`).

`build.sh` itself survives kaniko's `--cleanup` because it is a subPath **mount** (like the busybox
share), but its **shebang interpreter must also live on a `--cleanup`-surviving mount** — the chart's
`build.sh` uses `#!/busybox/sh`, not `#!/bin/sh`. `/bin/sh` sits on the ephemeral root filesystem that
`--cleanup` deletes, so a `#!/bin/sh` shebang makes the *second* `cexec kaniko build.sh` in a pod fail
with the interpreter missing (the kernel reports the script itself as "not found", exit 127); `#!/busybox/sh`
resolves against the durable busybox share and keeps repeated builds working. This is the same
"anchor everything a repeat build touches on a durable mount" rule as the `workingDir` and busybox-share
choices above (chart-side; `charts/kubecoder/files/kaniko/build.sh`).

### Init ordering + reserved names

Each isolated build tool's `<use>-busybox-share` init is placed **immediately before that tool's
native sidecar** in `initContainers`, so `/busybox` is populated before the native sidecar's `sleep`
runs. This ordering is **load-bearing for native-sidecar startup**: the kaniko sidecar
(`restartPolicy: Always`) runs its `sleep` out of the share-populated `/busybox`, and Kubernetes
requires each native sidecar to reach *Started* before the next init runs — emit the share-init
*after* the sidecar and the sidecar can never start (its `sleep` isn't on PATH yet), so the share-init
never runs either: a deadlock. The share-init(s) still precede samba/home-seed (home-seed stays
always-last). The same constraint binds in reverse: the pair must be **emitted or omitted together**,
so a dropped selector takes both — they come from one pass over the composed `tools` entries, which is
what makes a half-drop unrepresentable rather than merely avoided. The reserved-tool-name guard reserves
**only** the derived `<use>-busybox-share` name, and **only when the isolated toolchain is
selected** (the samba reserve-when-emitted parallel); a colliding tool name is `ManifestInvalid`. The
kaniko sidecar's own name (`= use`) is deliberately **not** reserved — its effective name *is* `use`,
so reserving it would reject the very selector that emits it; that name is already protected by the
contract layer's cross-form tool-name dedup.

### Restart fingerprint

Neither new object churns the restart fingerprint ([sync.md](../lifecycle/sync.md)). The kaniko
sidecar is an annotated tool → the `tools` member (its deterministic env, incl. PATH, is stable). The
unannotated `<use>-busybox-share` init rides in the `services` member deterministically — identical
on the running pod and a freshly composed candidate — exactly as the (also unannotated) samba
sidecar does, so it produces no delta.
