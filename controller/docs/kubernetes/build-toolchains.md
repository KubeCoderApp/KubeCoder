# Build toolchains (D144)

Two coupled capabilities on a catalog toolchain (`ToolchainConfig`,
[config-model.md](../config/config-model.md)): the per-tool **run properties** the worker's `cexec`
needs, and the **isolated build-tool composition** — a `/work`-only shape for a root, non-interactive
build tool. The parity shape every other tool sidecar gets, and the pod's init-container ordering,
are [sidecars.md](sidecars.md).

## Run properties: `shell` + `skipParityChecks`

- **`shell`** (`str`, default `"bash"`) — the login shell `cexec` runs the remote command under. A
  general dev toolchain runs under `bash -lc`; a near-scratch build image (`kaniko:debug` carries
  only a static busybox) has no `bash`, so its catalog entry sets `shell: sh`.
- **`skipParityChecks`** (`bool`, default `false`) — suppresses `cexec`'s advisory passwd/HOME parity
  warnings for this tool. A busybox base ships no `getent`/passwd entry, so the warning ("I have no
  name!") is a false alarm. It grants no capability.

Both are **catalog-only** — on `ToolchainConfig`, never on the repo-manifest `ToolchainSelector`, so a
repo just writes `{use: kaniko}` — and a blank or whitespace-only `shell` refuses controller startup,
the same fail-loud posture as the `shmSize`/`activationWrapper`/memory guards: an empty login shell is
a config error, not a synonym for the default.

## The tool-activation channel is a per-tool object

The run properties reach `cexec` on the env ConfigMap's `tool-activation.json` key
([env-configmap.md](env-configmap.md)) — a sibling raw-JSON file rather than a `WorkerEnvConfig`
field, which keeps it off the Go-codegen closure and its drift gate. One **object** per tool, keyed by
the container name `cexec` targets (an inline `ManifestTool` by `.name`, a toolchain by its selector's
`.use`):

```json
{ "shell": "<always emitted, default bash>",
  "skipParityChecks": "<always emitted, default false>",
  "activationWrapper": ["<argv; the key is OMITTED ENTIRELY when there is no wrapper>"] }
```

`shell` and `skipParityChecks` are always present; `activationWrapper` appears only when the tool
declares one — never `null`, never `[]`. An all-defaults tool serialises as exactly
`{"shell":"bash","skipParityChecks":false}`, which is what every inline tool folds to. The map is `{}`
only when composition emits no tool sidecar at all: a manifest with no `tools`, or one whose every
entry is a selector dropped for naming no catalog toolchain.

## The isolated build-tool composition

A `ToolchainConfig` declaring **both** `buildScript` (the chart ConfigMap holding `build.sh`) and
`busyboxShareImage` (the image whose busybox is copied into the shared `/busybox` volume — an upstream
`busybox:musl`, never via `registry:5000`) is an **isolated build tool**: the composer emits the
`/work`-only kaniko shape rather than the D117 parity shape. Declaring exactly one of the pair refuses
startup — an incompletely-declared isolated tool.

Everything below is gated on the toolchain being **selected** by the manifest **and present in the
catalog**: a deployment or manifest that does not select it composes byte-for-byte identically, and so
does one selecting a name the catalog lacks (the selector is dropped with a warning —
[admission.md](../lifecycle/admission.md)).

### The kaniko sidecar

A keep-alive native sidecar (`restartPolicy: Always`, an explicit `sleep infinity` command), composed
from the raw catalog `container` dict exactly as the parity path's shallow copy — so
image/command/args/`env`/`resources`/`securityContext` pass through verbatim, and it stays inside the
startup guard that requires every catalog container to declare `resources.limits.memory` and an
explicit `command`. From there it diverges:

- **Root** comes from the raw container's `securityContext.runAsUser: 0` (chart-supplied). The
  pods/exec API cannot set a uid, so the composer invents no uid field; the raw `securityContext`
  overrides the pod-level env uid, the same mechanism samba and the home-seed init rely on.
- **Mounts are exactly three** — `/work`, the busybox share read-only at `/busybox`, and the
  `build.sh` ConfigMap subPath read-only at `/usr/local/bin/build.sh` — and any raw-declared
  `volumeMounts` are dropped, so a catalog-declared mount is silently ignored. None of the parity
  stack: no home stack, no shared `/tmp` or `/run/user`, no kubeconfig, no catalog secret, no
  `/dev/shm` even if `shmSize` were set. This mirrors samba's `/work`-only confinement
  ([samba-work-share.md](../../../docs/platform/samba-work-share.md)) — a root compromise is
  structurally confined to `/work`.
- **`env` is untouched** — the catalog env passes through verbatim with no controller `HOME` and no
  `KUBECODER_*` platform block. `PATH` is catalog-supplied (`/usr/local/bin:/kaniko:/busybox`) and
  rides the raw-dict copy; the controller synthesizes none of it.
- **`workingDir` is fixed to `/work`**, overriding whatever the catalog container declared. Otherwise
  the sidecar inherits the kaniko image's `WORKDIR /workspace` on the ephemeral root filesystem: the
  first build's `--cleanup` deletes that root fs, and since the pods/exec API `chdir`s into the
  configured `workingDir` before running anything, every later `cexec kaniko` fails at the OCI-runtime
  level (`chdir to cwd ("/workspace") … no such file or directory`, exit 125). `/work` is a non-root
  mount `--cleanup` leaves intact, so the exec cwd stays alive across repeated builds in one pod.

### The busybox share-init and the shared volume

A run-to-completion init container named `<use>-busybox-share` populates the share before the pod is
Ready, mirroring the home-seed init's root-`cp` shape: it runs the `busyboxShareImage` as root
(`securityContext: {runAsUser: 0}`) so the copy preserves ownership, under the locked recipe
`["sh", "-c", "cp -a /bin/* /busybox"]` (the glob needs a shell to expand; busybox's default shell is
`sh`), and mounts the `busybox-<use>` **emptyDir** read-write at `/busybox` — the same emptyDir the
kaniko sidecar mounts read-only. It carries **no** `restartPolicy` key, so it is a run-to-completion
init rather than a native sidecar and finishes before Ready, leaving `/busybox` populated for a later
`cexec kaniko`. The busybox survives kaniko's `--cleanup` because it is a mount (kaniko's ignore list
spares non-root mounts); the `readOnly` is belt-and-suspenders, not the mechanism. Where the init sits
among the pod's other init containers is load-bearing for native-sidecar startup and is stated once,
in [sidecars.md](sidecars.md).

The share-init declares no `resources` at all, so the startup memory guard has nothing to check and
the composer's memory-request zeroing (D124, [pod-composition.md](pod-composition.md)) leaves it
alone — Kubernetes defaults a request only *from* a limit.

### The build-script ConfigMap volume

The chart delivers a ConfigMap named by `buildScript`; the composer adds it as ConfigMap volume
`build-script-<use>` with `defaultMode: 0o755` (executable — the samba config-mode precedent),
subPath-mounted read-only at `/usr/local/bin/build.sh` from the ConfigMap key `build.sh`. The script
survives kaniko's `--cleanup` because it is a subPath mount, but **its shebang interpreter has to live
on a surviving mount too**, so the chart's `build.sh` uses `#!/busybox/sh`: `/bin/sh` sits on the
ephemeral root filesystem `--cleanup` deletes, and a `#!/bin/sh` shebang makes the *second*
`cexec kaniko build.sh` in a pod fail with the kernel reporting the script itself as not found (exit
127). Anchoring everything a repeat build touches on a durable mount is the same rule `workingDir` and
the busybox share follow.

### Reserved names, and the restart fingerprint

The reserved-tool-name guard reserves **only** the derived `<use>-busybox-share` name, and only when
the isolated toolchain is selected — the same reserve-when-emitted rule samba follows, so a tool with
that name still composes where nothing emits the init; a collision is `ManifestInvalid`. The kaniko
sidecar's own name (`= use`) is deliberately not reserved: its effective name *is* `use`, so reserving
it would reject the very selector that emits it, and the contract layer's cross-form tool-name dedup
already protects it.

Neither object churns the [restart fingerprint](../lifecycle/sync.md). The kaniko sidecar is an
annotated tool compared as a `tools` member, and its content (env including `PATH`) is deterministic.
The unannotated `<use>-busybox-share` init is classified with the catalog-service sidecars and is
identical on the running pod and a freshly composed candidate — exactly as the (also unannotated)
samba sidecar is — so it produces no delta.
