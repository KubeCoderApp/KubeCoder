# Cluster quirks

Two properties of image volumes that constrain how KubeCoder composes pods and how the images it
mounts are laid out. Neither is a KubeCoder design choice: both are how a cluster has been seen to
behave, and everything here is authored so that it works on one that does.

## ImageVolume `subPath` is silently ignored

On some clusters a `subPath` on an `image` (ImageVolume) volume **does nothing**: the mount lands
the **entire image root**, with no event, warning or error. The pod runs healthy, so the failure is
silent — a manifest expecting a narrowed view gets the whole image and only finds out when the wrong
files turn up.

This is an observation, not a general Kubernetes statement: it was seen on Kubernetes `v1.35.6` with
containerd `2.1.6`. Mount an image whole and again with a `subPath`, and `/proc/self/mountinfo`
shows both with source root `/`, where an honoured `subPath` would read the directory it names.
ImageVolume itself works there; only the narrowing is broken in the CRI image-volume path.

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
