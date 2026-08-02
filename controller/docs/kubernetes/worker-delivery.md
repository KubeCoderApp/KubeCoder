# Worker delivery and image pull policy

How the worker binary and the VS Code extension reach the env pod, and the pull policy every
container built from a `controllerConfig` image carries. The pod that mounts them is
[pod-composition.md](pod-composition.md); the mount inventory around it is [mounts.md](mounts.md).

## The worker is a read-only ImageVolume (D121)

The worker ships as its own small `scratch` image (`worker/Dockerfile`) that is never *run*. The
composer declares it as a Kubernetes **ImageVolume** whose `reference` is `images.worker` —
`readOnly: true`, no `subPath`, so the whole image root lands as-is. Nothing is staged or written
there at runtime: there is **no worker-staging init container**.

**The image root *is* the binaries directory**, so mounting the image is mounting `bin`. It carries
five entries and nothing else:

- **`worker`** — the single static Go binary. The dev container's `args` invoke it by absolute path
  with no subcommand; the binary dispatches on `basename(argv[0])`, so the invocation name *is* the
  mode.
- **`cexec`** — a relative symlink to `worker`, baked in at build time (D079), which is what makes
  the in-pod exec client available without a runtime step.
- **`cexecd`** — the same trick for the exec daemon every tool sidecar runs as its container
  command.
- **`kc`** — the same relative symlink trick for the in-pod user CLI.
- **`track_build.py`** — the Jenkins build-tracking tool, the one entry that is not the Go binary or
  a link to it. It is copied in at build time from `tools/ai_workflow/` (the Dockerfile's context is
  the workspace root), so there is exactly one copy in git and nothing is vendored. The image ships
  no interpreter and is never executed, so its `#!/usr/bin/env python3` shebang resolves against
  whatever container runs it — a sidecar without `python3` gets the file and cannot run it.

It lands at two paths, and the layout is what lets one image serve both: `/opt/kubecoder/bin` on the
dev container and every parity tool sidecar, and `/kubecoderenvtools/bin` on an isolated build tool
(D144), whose daemon therefore resolves at `/kubecoderenvtools/bin/cexecd` straight from the image
root. Neither mount narrows the image, because this cluster silently ignores `subPath` on an
ImageVolume ([cluster-quirks.md](../../../docs/platform/cluster-quirks.md)).

`WORKER_MOUNT_ROOT` (`/opt/kubecoder`) is the single constant both dev-container mount paths, the
`args[0]` path and the `PATH` lead derive from — the dev container's `PATH` starts with
`/opt/kubecoder/bin`, so every entry in the image root resolves by bare name there
([pod-env.md](pod-env.md)). It is itself **not a mount**: it is an ordinary directory of the dev
container's own image, holding two sibling ImageVolume mounts.

## The VS Code extension is a second ImageVolume, dev-container-only

The packaged `.vsix` (D095) ships as its own `scratch` image (`vscode-extension/Dockerfile`),
carrying `extension.vsix` at its image root and nothing else. Its `reference` is `images.vsix`, and
it mounts read-only at `/opt/kubecoder/share` — the `share` sibling the worker resolves relative to
its own executable, so nothing hardcodes a mount path. It is a file in an image, not a Go-embedded
blob, so it needs no runtime write.

**Only the dev container mounts it**, and nothing gates that on the toolchain: no tool sidecar,
parity or isolated, runs the VS Code tunnel that installs the extension, so none receives it.

Two images rather than one is what makes that split possible: every container running a daemon needs
the binaries, and only the dev container needs the extension. The `.local` home overlay is the third
ImageVolume in the pod and works the same way ([home-and-overlays.md](home-and-overlays.md)).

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
- **The three ImageVolumes** (`images.worker`, `images.vsix`, `images.localHome`) declare
  `pullPolicy: Always` as a field of the volume's `ImageVolumeSource` — a different API surface from
  a container's `imagePullPolicy`, but the same interim measure. Declaring it explicitly is what
  makes the volumes re-pull: the kubelet's implicit-`Always` rule fires only for a reference ending
  in the literal `:latest`, and the deployed worker and vsix references do not. The chart's defaults
  are `registry:5000/kubecoder-worker:latest` and `registry:5000/kubecoder-vsix:latest`, but the
  values the dev and prd deployments render carry `dev-latest` and `prd-latest` — mutable tags that
  the implicit rule does not match, so without the explicit policy the volume resolves
  `IfNotPresent`, never re-pulls a cached tag on the single shared node, and worker fixes stay
  invisible.

The policy is not a restart-fingerprint member — neither the profile member nor the tool-content
member reads it ([sync.md](../lifecycle/sync.md)) — so declaring it restarts nothing; it takes effect
on the next pod recreate.
