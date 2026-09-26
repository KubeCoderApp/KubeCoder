# Cluster quirks

Properties of the prd homelab cluster that constrain how KubeCoder composes pods and how manifests
and the chart reference images. None is a KubeCoder design choice — they are environment facts
everything here has to be authored around.

## ImageVolume `subPath` is silently ignored

On this cluster a `subPath` on an `image` (ImageVolume) volume **does nothing**: the mount lands the
**entire image root**, with no event, warning or error. The pod runs healthy, so the failure is
silent — a manifest expecting a narrowed view gets the whole image and only finds out when the wrong
files turn up.

This is the observed environment, not a general Kubernetes statement: microk8s, Kubernetes `v1.35.6`,
containerd `2.1.6`. It was reproduced in the `development` namespace by mounting `ubuntu:24.04` whole
and again with `subPath: etc` — both listed the full image root, and `/proc/self/mountinfo` showed
each with source root `/`, where an honoured `subPath` would read `/etc`. ImageVolume itself works
here; only the narrowing is broken in the CRI image-volume path.

The consequence: **KubeCoder never puts a `subPath` on an ImageVolume.** It composes three images
this way, and each mount lands the whole image root —

- the **worker ship image**, whose root is the binaries directory, at `/opt/kubecoder/bin` on the
  dev container and every parity tool sidecar (D121) and at `/kubecoderenvtools/bin` on the
  image-builder sidecar
  ([worker-delivery.md](../../controller/docs/kubernetes/worker-delivery.md));
- the **vsix ship image**, whose root holds `extension.vsix` alone, at `/opt/kubecoder/share` on the
  dev container (D095);
- the **local-home image** at `$HOME/.local` (D075), where `.local/bin/claude` lives
  ([home-and-overlays.md](../../controller/docs/kubernetes/home-and-overlays.md)).

Any future ImageVolume must be laid out so **the image root is exactly what the mount path should
contain**. That is the rule the worker and vsix images follow rather than working around: the
binaries image root *is* `bin`, so both of its very different mount paths get the same correct
directory, and the extension needs a directory of its own precisely because it belongs at a
different path.

The quirk is specific to the image-volume path. `subPath` works normally on the volume types
KubeCoder does narrow: the per-file kubeconfig Secret projections, the samba config files, and the
writable `hostPath` mounts all use it and behave as expected.

## A mount nests inside an ImageVolume only where the mountpoint already exists

Kubelet will not create a mountpoint inside an ImageVolume: the CRI mounts one read-only regardless
of what the pod spec asks for, so a nested mount whose target directory is absent from the image root
fails the pod at `runc create` (`make mountpoint "…": read-only file system`). Dropping `readOnly`
from the spec changes nothing.

Where the target **does** exist in the image root, nesting works normally and the nested volume is
writable — an `emptyDir` over an image's existing `var/`, or a ConfigMap mounted as a *directory*
over an existing directory, both mount fine. The same ConfigMap as a `subPath` **file** whose target
does not exist fails with the identical error.

This is what forces the image-builder sidecar's two `/kubecoderenvtools` mounts to be **siblings**
rather than the socket volume nesting under the ship-image mount: that image is `scratch` and its
root is almost flat — its entries are files and symlinks, plus the one directory holding the client
symlink ([sidecars.md](../../controller/docs/kubernetes/sidecars.md)). The same rule is why
`/opt/kubecoder` on the dev container is an ordinary directory of the dev image holding two sibling
ImageVolume mounts, rather than a mount with volumes nested inside it.

## `registry:5000` holds only the operator's own images

The homelab internal registry `registry:5000` is **not** a Docker Hub mirror or a pull-through cache.
It holds only the operator's own images — their apps plus a few custom base images. A general image
is simply not there: `registry:5000/busybox` returns `NAME_UNKNOWN`, and the catalog
(`curl http://registry:5000/v2/_catalog` from an in-cluster pod) is all homelab-specific repos.
KubeCoder's own images come from it — the four controller-pod containers, the bot, the MCP adapter,
the worker and vsix ship images, the dev and local-home images, the toolchain images and samba are
all `registry:5000/<image>`.

The node **can** reach upstream registries directly, so the rule when authoring any pod spec, catalog
entry or env manifest is: **reference a general base image by its upstream source, never through
`registry:5000`.** The chart's own `controllerConfig` is the worked example — `postgres:18`,
`opensearchproject/opensearch:2`, `rabbitmq:4.3-management`, `rustfs/rustfs:latest`,
`ghcr.io/plumber-cd/terraform-backend-git:v0.1.11` and the image builder's
`registry.gitlab.com/gitlab-ci-utils/container-images/kaniko:debug` are all upstream references.
(`registry:5000/debian` does exist, but it is the operator's *own* debian base, not a Docker Hub
mirror.)

Choosing a base image for a **tool sidecar** carries one further constraint that is not a cluster
property: `cexec` runs every remote command under `bash -lc`, so the image must carry `bash`
([cexec-tool-activation.md](../../worker/docs/cexec-tool-activation.md)).
