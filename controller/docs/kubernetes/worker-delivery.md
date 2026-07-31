# Worker delivery and image pull policy

How the worker binary reaches the env pod, and the pull policy every container built from a
`controllerConfig` image carries. The pod that mounts it is
[pod-composition.md](pod-composition.md); the mount inventory around it is [mounts.md](mounts.md).

## The worker is a read-only ImageVolume (D121)

The worker ships as its own small `scratch` image (`worker/Dockerfile`) that is never *run*. The
composer declares it as a Kubernetes **ImageVolume** whose `reference` is `images.worker`, and mounts
the image root at `/opt/kubecoder` on the dev container — `readOnly: true`, no `subPath`, so the
whole tree lands as-is. Nothing is staged or written there at runtime: there is **no worker-staging
init container**.

The image lays out five things under that root, plus one at the root itself:

- **`bin/worker`** — the single static Go binary. The dev container's `args` invoke it by absolute
  path with no subcommand; the binary dispatches on `basename(argv[0])`, so the invocation name *is*
  the mode.
- **`bin/cexec`** — a relative symlink to `worker`, baked in at build time (D079), which is what
  makes the in-pod exec client available without a runtime step.
- **`bin/cexecd`** — the same trick for the exec daemon every tool sidecar runs as its container
  command.
- **`bin/kc`** — the same relative symlink trick for the in-pod user CLI.
- **`cexecd`** (at the image *root*) — a relative symlink to `bin/cexecd`. The isolated build tool
  (D144) mounts this image at `/kubecoderenvtools/bin` rather than `/opt/kubecoder`, so this entry is
  what makes its daemon resolve at `/kubecoderenvtools/bin/cexecd`.
- **`share/extension.vsix`** — the packaged VS Code session-restore extension, located by the worker
  relative to its own executable and installed read-only from the mount (D095). It is a file in the
  image, not a Go-embedded blob, so it needs no runtime write.

Because every mode is one file behind a relative symlink, `WORKER_MOUNT_ROOT` is the single
constant the mount path, the `args[0]` path and the `PATH` lead all derive from — the dev container's
`PATH` starts with `/opt/kubecoder/bin` so `worker`, `cexec` and `kc` all resolve
([pod-env.md](pod-env.md)). The `.local` home overlay is the other ImageVolume in the pod and works
the same way ([home-and-overlays.md](home-and-overlays.md)).

## Every config-image container declares `imagePullPolicy: Always` (D145)

The images the chart places on the cluster are not version-pinned — they float on mutable tags — so a
node already holding a layer would keep serving a stale rebuild. Until pinning lands, every container
whose image comes from `controllerConfig` carries an explicit `Always`: the dev container, the
service and toolchain sidecars, the home-seed init that runs the dev image, the samba sidecar, and an
isolated build tool's busybox share-init.

Most of them get it from the raw `container` / `mainContainer` dict, where the chart declares it and
the composer copies it through wholesale — no controller code is involved. The three that build their
container dict **from scratch** — `_home_seed_init`, `_samba_sidecar` and `_busybox_share_init` —
declare it themselves from `CONFIG_IMAGE_PULL_POLICY`, because no raw dict reaches them
(`busyboxShareImage` and `samba.image` are bare string config fields, and the home-seed copies only
`image` out of the profile).

The policy is stated even where the kubelet's default would already yield `Always`, so that these
sites plus the chart's own `controllerConfig` block are the whole removal checklist when pinning
lands and no part of the sunset is invisible to a grep.

One carve-out and one different API surface:

- **Author-supplied inline manifest tool images** get no policy. They are used exactly as the repo
  author specifies, and `ManifestTool` is `extra="forbid"` with no such field.
- **The two ImageVolumes** (`images.worker`, `images.localHome`) declare `pullPolicy: Always` as a
  field of the volume's `ImageVolumeSource` — a different API surface from a container's
  `imagePullPolicy`, but the same interim measure. Declaring it explicitly is what makes the volumes
  re-pull: the kubelet's implicit-`Always` rule fires only for a reference ending in the literal
  `:latest`, and the deployed worker reference does not. The chart's default is
  `registry:5000/kubecoder-worker:latest`, but the values the dev and prd deployments render carry
  `dev-latest` and `prd-latest` — mutable tags that the implicit rule does not match, so without the
  explicit policy the volume resolves `IfNotPresent`, never re-pulls a cached tag on the single
  shared node, and worker fixes stay invisible.

The policy is not a restart-fingerprint member — neither the profile member nor the tool-content
member reads it ([sync.md](../lifecycle/sync.md)) — so declaring it restarts nothing; it takes effect
on the next pod recreate.
