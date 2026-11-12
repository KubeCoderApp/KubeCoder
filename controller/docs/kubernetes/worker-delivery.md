# Worker delivery

How the worker binary and the VS Code extension reach the env pod. The pod that mounts them is
[pod-composition.md](pod-composition.md); the mount inventory around it is [mounts.md](mounts.md).

## The worker is a read-only ImageVolume (D121)

The worker ships as its own small `scratch` image (`worker/Dockerfile`) that is never *run*. The
composer declares it as a Kubernetes **ImageVolume** whose `reference` is `images.worker` —
`readOnly: true`, no `subPath`, so the whole image root lands as-is. Nothing is staged or written
there at runtime: there is **no worker-staging init container**.

**The image root *is* the binaries directory**, so mounting the image is mounting `bin`. It carries
six entries and nothing else, every one of them the Go binary or a link to it:

- **`worker`** — the single static Go binary. The dev container's `args` invoke it by absolute path
  with no subcommand; the binary dispatches on `basename(argv[0])`, so the invocation name *is* the
  mode.
- **`cexec`** — a relative symlink to `worker`, baked in at build time (D079), which is what makes
  the in-pod exec client available without a runtime step.
- **`cexecd`** — the same trick for the exec daemon every tool sidecar runs as its container
  command.
- **`kanikod`** — the same trick for the build daemon the image-builder sidecar runs as its command
  ([sidecars.md](sidecars.md)).
- **`renderpolicy`** — the same trick for the managed policy render the policy-render init runs as
  its command ([home-and-overlays.md](home-and-overlays.md)).
- **`kc`** — the same relative symlink trick for the in-pod user CLI.

Plus one subdirectory, `imagebuilder/`, holding the single symlink **`kaniko`** — the image builder's
client. It is the one dispatch name that cannot sit at the image root, because this image is itself
built by kaniko and kaniko drops any entry whose last path component is `kaniko`
([binary-modes.md](../../../worker/docs/binary-modes.md)). The composer's
`WORKER_IMAGE_BUILDER_BIN_DIR` and the Dockerfile's landing path are one contract, pinned by a test
in each repo half.

It lands at two paths, and the layout is what lets one image serve both: `/opt/kubecoder/bin` on the
dev container, the policy-render init and every parity tool sidecar, and `/kubecoderenvtools/bin` on the image-builder
sidecar, whose daemon therefore resolves at `/kubecoderenvtools/bin/kanikod` straight from the image
root. Neither mount narrows the image, because this cluster silently ignores `subPath` on an
ImageVolume ([cluster-quirks.md](../../../docs/platform/cluster-quirks.md)).

`WORKER_MOUNT_ROOT` (`/opt/kubecoder`) is the single constant both dev-container mount paths, the
`args[0]` path and the two `PATH` leads derive from — the dev container's `PATH` starts with
`/opt/kubecoder/bin` followed by its `imagebuilder` subdirectory, so every mode resolves by bare name
there ([pod-env.md](pod-env.md)). It is itself **not a mount**: it is an ordinary directory of the
dev container's own image, holding two sibling ImageVolume mounts.

## The VS Code extension is a second ImageVolume, dev-container-only

The packaged `.vsix` (D095) ships as its own `scratch` image (`vscode-extension/Dockerfile`),
carrying `extension.vsix` at its image root and nothing else. Its `reference` is `images.vsix`, and
it mounts read-only at `/opt/kubecoder/share` — the `share` sibling the worker resolves relative to
its own executable, so nothing hardcodes a mount path. It is a file in an image, not a Go-embedded
blob, so it needs no runtime write.

**Only the dev container mounts it**, and nothing gates that on the toolchain: no sidecar runs the
VS Code tunnel that installs the extension, so none receives it.

Two images rather than one is what makes that split possible: every container running a daemon needs
the binaries, and only the dev container needs the extension. The `.local` home overlay is the third
ImageVolume in the pod and works the same way ([home-and-overlays.md](home-and-overlays.md)).

**Both references are the app's Build-Main pins, composed as written.** `images.worker` and
`images.vsix` are never resolved to a digest and carry no `pullPolicy`, so the tag decides and a pin
pulls `IfNotPresent`. They move only with a Build-Main or a promotion, like the rest of the app; the
`.local` volume is an environment-facility image and is composed by digest
([pod-composition.md](pod-composition.md), D274).
