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

The consequence: **KubeCoder never puts a `subPath` on an ImageVolume.** It composes two images this
way, and each mount lands the whole image root and reaches its content by the in-image path instead —

- the **worker ship image**, at `/opt/kubecoder` on the dev container and every parity tool sidecar
  (D121) and at `/kubecoderenvtools/bin` on an isolated build tool, referenced as `bin/worker`,
  `bin/cexec`, `bin/cexecd`, `bin/kc`, the root-level `cexecd` and `share/extension.vsix`
  ([worker-delivery.md](../../controller/docs/kubernetes/worker-delivery.md));
- the **local-home image** at `$HOME/.local` (D075), where `.local/bin/claude` lives
  ([home-and-overlays.md](../../controller/docs/kubernetes/home-and-overlays.md)).

Any future ImageVolume must be laid out so the needed path is reachable from the image **root**, and
a container that mounts it somewhere other than the canonical root needs its own root-level entry —
which is why the ship image bakes `cexecd` at the root as well as under `bin/`.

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

This is what forces the isolated build tool's three `/kubecoderenvtools` mounts to be **siblings**
rather than nested under the ship-image mount: that image is `scratch` and carries only `bin/` and
`share/` ([build-toolchains.md](../../controller/docs/kubernetes/build-toolchains.md)).

## `registry:5000` holds only the operator's own images

The homelab internal registry `registry:5000` is **not** a Docker Hub mirror or a pull-through cache.
It holds only the operator's own images — their apps plus a few custom base images. A general image
is simply not there: `registry:5000/busybox` returns `NAME_UNKNOWN`, and the catalog
(`curl http://registry:5000/v2/_catalog` from an in-cluster pod) is all homelab-specific repos.
KubeCoder's own images come from it — the four controller-pod containers, the bot, the MCP adapter,
the worker ship image, the dev and local-home images, the toolchain images and samba are all
`registry:5000/<image>`.

The node **can** reach upstream registries directly, so the rule when authoring any pod spec, catalog
entry or env manifest is: **reference a general base image by its upstream source, never through
`registry:5000`.** The chart's own catalog is the worked example — `postgres:18`,
`opensearchproject/opensearch:2`, `rabbitmq:4.3-management`, `minio/minio`, `busybox:musl` and
`registry.gitlab.com/gitlab-ci-utils/container-images/kaniko:debug` are all upstream references.
(`registry:5000/debian` does exist, but it is the operator's *own* debian base, not a Docker Hub
mirror.)

Choosing a base image for a **tool sidecar** carries one further constraint that is not a cluster
property: the image must carry the login shell its toolchain declares, `bash` by default
([build-toolchains.md](../../controller/docs/kubernetes/build-toolchains.md)).
