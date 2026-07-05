# Cluster quirks

Two properties of the prd homelab cluster that constrain how KubeCoder composes pods and how it
references images. Neither is a KubeCoder design choice — both are environment facts the pod
composer and the manifest/image authors have to work around. They are unrelated except that both
bite at image-and-manifest authoring time, so they live together here.

## ImageVolume `subPath` is silently ignored

On this cluster a `subPath` on an `image` (ImageVolume) volume **does nothing** — the mount lands the
**entire image root**, with no event, warning, or error. The pod runs healthy, so the failure is
silent: a manifest that expected a narrowed view instead gets the whole image and only discovers it
by the wrong files being present.

This is the **observed environment**, not a general Kubernetes statement: microk8s, Kubernetes
`v1.35.6`, containerd `2.1.6` (first seen on `v1.35.5`; the quirk survived the patch bump). It was
reproduced in the `development` namespace by mounting `ubuntu:24.04` whole and again with
`subPath: etc` — both mounts listed the full image root, and `/proc/self/mountinfo` showed each with
source root `/` (it would read `/etc` if the subPath were honoured). ImageVolume itself works here —
the *full* mount succeeds — only the `subPath` narrowing is broken in the CRI image-volume path.

The consequence for pod composition: **KubeCoder never puts a `subPath` on an ImageVolume.** It
composes two of them, and each mounts the whole image root and reaches the wanted content by its
in-image path rather than by narrowing:

- the **worker ship image** at `/opt/kubecoder` (D121) — the whole `scratch` image root, referenced
  as `bin/worker`, `bin/cexec`, `share/extension.vsix`;
- the **local-home `.local` image** at `$HOME/.local` (D075) — the whole local-home image root,
  where `.local/bin/claude` lives.

That is why the controller's [pod composition](../../controller/docs/kubernetes/pod-composition.md)
notes "no `subPath`" on both ImageVolumes and why [shared-home](shared-home.md) describes `.local` as
"mounting the local-home image's root directly." Any future ImageVolume must be laid out so the
needed path is reachable from the image **root** — you cannot narrow it with `subPath` here.

This is specific to the image-volume path. `subPath` works normally on the volume types KubeCoder
*does* narrow — the per-file kubeconfig Secret projections and the writable hostPath mounts both use
`subPath` and behave as expected.

## `registry:5000` holds only the operator's own images

The homelab internal registry `registry:5000` is **not** a Docker Hub mirror or pull-through cache.
It holds **only the operator's own images** — their apps plus a few custom base images. A general
image is simply not there: `registry:5000/busybox` returns `NAME_UNKNOWN`, and the catalog
(`curl http://registry:5000/v2/_catalog` from an in-cluster pod) is all homelab-specific repos.
KubeCoder's own images come from it — the chart references the controller/worker/bot and the dev
image as `registry:5000/<image>` — but nothing generic does.

The node **can** reach upstream registries directly, so the rule for authoring any pod spec or env
manifest is: **reference a general base image by its upstream source, not by `registry:5000`.** Use
`busybox:latest` / `debian:latest` (Docker Hub), never `registry:5000/busybox`. (`registry:5000/debian`
does exist, but it is the operator's *own* debian base — usable, but it is their image, not a Docker
Hub mirror.)

### A `cexec` tool-sidecar target image must carry the toolchain's declared shell

The most common place this bites is choosing an image for a manifest tool sidecar, because a sidecar
is a [`cexec`](../../worker/docs/cexec.md) target. `cexec` runs the remote command through the tool's
**per-tool login shell** — it assembles a `<shell> -lc` body and execs it in the sibling container.
That shell is a per-toolchain run property that **defaults to `bash`**, so by default the target image
must carry `bash`: a `bash`-less image (plain `busybox`/`alpine`, only `ash`/`sh`) **cannot be a
`cexec` target** unless the toolchain says otherwise — pick a bash-carrying image (debian/ubuntu-based,
or the dev image), *or* declare the shell the image does have.

A near-scratch image **can** be a `cexec` target when its toolchain declares `shell: sh` (slice 073 /
IC-02): `cexec` then assembles an `sh -lc` body and the busybox/`sh`-only image works. The kaniko build
toolchain does exactly this. Such an image also typically has no `getent`/passwd entry and a minimal
`HOME`, which `cexec`'s on-connect preflight would otherwise *warn* about (the `I have no name!` case,
unwritable `HOME`) — so the same toolchains set **`skipParityChecks: true`** to mute those
false-positive warnings. (The declared-activation-wrapper hard error is never muted; a broken wrapper
still fails loud.) In short: match the declared `shell` to what the image actually carries — `bash` by
default, `sh` for a near-scratch toolchain — and use `skipParityChecks` when the minimal image's
missing passwd/`HOME` are expected.
