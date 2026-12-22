# Volumes and mounts

The env pod's volume inventory and which container gets which mount. The home stack is the one part
split out, because its tiers have their own derivation rules
([home-and-overlays.md](home-and-overlays.md)); the parity stack a tool sidecar mounts is
[sidecars.md](sidecars.md), and the Pod itself is [pod-composition.md](pod-composition.md).

Every per-env hostPath resolves under the env's **nested** node-side root
`<zfsHostPath>/<slug>/envs/<hash>` (D122) through `layout.env_rel_path` — the same single derivation
storage provisions with, so a mounted dir and a provisioned dir cannot drift. The pool layout itself
is [storage-and-metadata.md](../state/storage-and-metadata.md). Every hostPath volume is
`DirectoryOrCreate`.

## The dev container's base mounts

Seven mounts, in the order the composer emits them, plus three conditional ones below:

| Mount | Volume | What it is |
| --- | --- | --- |
| `/opt/kubecoder/bin` (read-only) | worker ImageVolume | the worker binaries ([worker-delivery.md](worker-delivery.md), D121) |
| `/opt/kubecoder/share` (read-only) | vsix ImageVolume | the packaged VS Code extension (D095) |
| `/etc/kubecoder` | the env ConfigMap | the worker input contract ([env-configmap.md](env-configmap.md), D003) |
| `/work` | `work` hostPath | the source tree |
| `/var/lib/kubecoder-worker` | `state` hostPath | worker-private durable state (D099) |
| `/run/kubecoder` (writable) | per-pod `emptyDir` | the worker writes `env-name` here (D113), and the web editor listens on `editor.sock` in it ([the editor capability](../../../worker/docs/capabilities/editor.md)) |
| `/etc/claude-code` (read-only) | per-pod `emptyDir` | the managed Claude policy the policy-render init writes — the preamble, the managed settings and the hook scripts they register, and in a `fleetAdmin` env the MCP adapter registration (D137, [home-and-overlays.md](home-and-overlays.md)) |

`/opt/kubecoder` itself is not a mount — it is an ordinary directory of the dev image holding those
two ImageVolumes as siblings.

Four are shared onward. Every tool sidecar mounts `/work` identically, `/run/kubecoder`
**read-only** — so the dev container's worker stays the single writer of the env-name file while a
tool prompt can still read it — the worker ImageVolume read-only at the same `/opt/kubecoder/bin`,
which is where its exec daemon comes from, and the env ConfigMap at the same `/etc/kubecoder`, byte
for byte the dev container's mount, so the activation map a `cexec` resolves a target against is
readable from inside a sidecar too ([sidecars.md](sidecars.md)). A catalog service that sets
`mountWork` takes `/work` as well, and none of the other three. The vsix volume, `state` and the
first two conditional mounts below reach nothing else, and `/etc/claude-code` nothing but the
policy-render init that writes it ([home-and-overlays.md](home-and-overlays.md)).

Two more reach the dev container and nothing else, each on its own condition.

The **image builder's socket `emptyDir`**, at `/run/kubecoder-exec/kaniko`, in an environment that
composes a builder — without it the `kaniko` client could not reach the build daemon at all. Parity
sidecars need no counterpart: their sockets sit in the shared runtime scratch below
([sidecars.md](sidecars.md)).

The **sshd volume**, at `/run/kubecoder-sshd`, in a deployment that enables the SSH transport. Here
the dev-only scope is the point rather than a consequence: the worker renders the env's SSH **host
private key** into it alongside `sshd_config`, `authorized_keys` and the host certificate
([the sshd capability](../../../worker/docs/capabilities/sshd.md)). So it is `medium: Memory` with a
`1Mi` cap — the key never reaches node disk, and a tmpfs page counts against the pod's memory limit,
which four short files can afford — and it is mounted on no sidecar at all, unlike its near-namesake
below.

`/run/kubecoder` exists because `/run` is root-owned `0755` and the dev container is non-root, so the
worker cannot create a path there directly. It is not a home overlay — the path is outside `$HOME` —
so it is a standalone `emptyDir` plus a fixed-literal mount, the same shape `/etc/claude-code` and
the sshd volume use. Nothing SSH-related goes in it: it is node-backed and every parity sidecar
mounts it read-only, which is exactly what the host key must avoid. The **controller** pod has an
unrelated memory-backed volume of its own at that same literal path
([controller-pod-containers.md](../../../docs/platform/controller-pod-containers.md#the-pods-volume-set));
this page covers the env pod's.

The third conditional mount is shared onward: the **secret files**, a read-only Secret volume at
`/run/secrets`, in an environment whose manifest lists `secretFiles` — mounted by every tool sidecar
as well and by nothing else
([secrets-and-kubeconfig.md](secrets-and-kubeconfig.md#secret-files-d279)).

## Shared runtime scratch

Two plain `emptyDir`s — `/tmp` and `/run/user/<home_uid>` — are mounted at identical paths into the
dev container **and** every tool sidecar (D117), so a unix socket, an X or wayland socket, or a build
artefact created in one is reachable from the other. They are **mounts only**: no `TMPDIR` or
`XDG_RUNTIME_DIR` is set, since propagating environment into a `cexec` session is the worker's
mirror's job.

No service sidecar mounts either, and past the tool sidecars above — native sidecars, so
`initContainers` entries themselves — exactly one init container mounts one: the home-seed init,
which takes the shared `/tmp` aside to set its **sticky bit** and nothing more
([home-and-overlays.md](home-and-overlays.md)). `emptyDir` has no mode field, so the bit cannot come
from the volume spec — and it is needed, because the kubelet leaves the mount world-writable and
Claude Code refuses to bind its cross-session messaging socket directory under a world-writable
parent that lacks it. `chmod a+t` adds that one bit and leaves the rest of the mode alone, so
`fsGroup`'s setgid survives. `/run/user/<home_uid>` keeps the mode the kubelet gives it: no
`XDG_RUNTIME_DIR` points at it, so nothing creates a socket directory there to be vetted.

`/run/user/<home_uid>` is what makes a parity tool sidecar reachable: its exec daemon binds
`cexec-<container>.sock` **directly in that emptyDir**, so one string serves both the daemon that
binds it and the `cexec` that dials it, with no new volume and no new mount. The volume root is the
deepest directory available on purpose — the daemon binds and never creates directories, and the only
thing that could create a subdirectory there is a kubelet `subPath`, which would make it root-owned
and unwritable by the env uid.

## Service data

An enabled catalog service that declares a `dataPath` hostPath-mounts its own directory at
`<env root>/sidecars/<service>` (D096) into its sidecar, at the in-container path the catalog names,
so the service's data outlives a restart. The directory is named by the service's catalog key, the
same name the bring-up provisions it under. Only that sidecar mounts it; the catalog shape is
[catalogs.md](../config/catalogs.md).

## Shared-repo overmounts (D122)

A manifest extra repo marked `shared: true` is cloned once per **project** at
`<zfsHostPath>/<slug>/repos/<repo-slug>` — a sibling of `envs/`, not under any env's `work/` — and
hostPath-mounted at `/work/<path>`, an overmount on top of the per-env `work` volume. Every env of
the project then sees one working tree at the path the manifest chose. An ordinary extra clones in
place under `work/<path>` and gets no overmount.

**Four container classes carry the overmount**, each right after its own `/work` mount, off one
derivation: the dev container, every tool/toolchain parity sidecar, the samba share, and a catalog
service that sets `mountWork` ([sidecars.md](sidecars.md)). Wherever `/work` resolves to the env's
tree, `/work/<path>` resolves to the shared checkout — a `cexec` into a sidecar and a browse over
SMB see what the dev container sees. Without the overmount that path falls through to the per-env
`work` volume, which holds nothing there: a shared repo is cloned outside every env's `work/`. A
catalog service sidecar without `mountWork` and the image-builder sidecar compose no `/work` at all
— the builder's exact two-mount set is what makes a shared checkout unreachable from a build
([sidecars.md](sidecars.md)).

`<repo-slug>` comes from `gitclient.repo_slug`, the same derivation the clone side uses, so the mount
source is exactly the folder the controller populated; the clone is fully populated before the pod
that mounts it starts. The volume is named `sharedrepo-<repo-slug>` — deliberately not a `shared-`
prefix, which would false-match the `shared-tmp` runtime volume in any name-based classification.

`validate_shared_repos` runs at the compose seam, before any of those reads, and raises
`ManifestInvalid` (restart `422`; at bring-up the env enters
[recovery mode](../lifecycle/recovery-mode.md)) for an unparseable url, a derived slug
that is not a valid DNS-1123 label, or two shared repos deriving one clone folder. A duplicate mount
`path` is already rejected across *all* repos by the manifest contract, which is strictly broader.
The one collision the contract cannot see is a `path` naming the **primary** repo's checkout
directory — the overmount would land the other repo's clone on top of `/work/<primary>`, hiding the
env's own `.kubecoder/config.yaml`. `validate_primary_repo_path` refuses that controller-side
([manifest-guards.md](../lifecycle/manifest-guards.md)).

A shared repo changes the pod's **mount set**, so an add, remove or toggle reaches an environment
through the pod recreate a [restart](../lifecycle/restart.md) performs. The clone, collection and
dead-weight model behind the pool is [shared-repos.md](../state/shared-repos.md).

## No container holds a Kubernetes credential (D136)

`automountServiceAccountToken: false` on the pod means the kubelet injects a ServiceAccount token
into **no** container, and no container mounts one by any other route either. Nothing in the pod
calls the API server — `cexec` reaches a sibling over a unix socket
([exec-socket.md](../../../worker/docs/exec-socket.md)), and the worker daemon, `kc` and the VS Code
extension never touch it — so there is no credential for a compromised sidecar to find. The wider
posture is [pod-internal-trust.md](../../../docs/platform/pod-internal-trust.md).

## Volume names are disjoint by construction

The fixed names (`worker`, `vsix`, `env-config`, `work`, `state`, `run-kubecoder`, `etc-claude-code`,
`sshd`, `secret-files`, `home`, `shared-tmp`, `run-user`, `samba-config`) and the derived prefixes
(`home-`, `svc-`, `shm-`, `sharedrepo-`, and `execsock-` for the image builder's socket volume)
cannot collide across families — the prefixes are disjoint. Within one, a name built from a dict
key (a service name, a container name) is unique by construction; one *derived* from an
author-written string is not, and an admission guard is what makes it so: `validate_home_overlays`
refuses two entries deriving one `home-` volume, and `validate_shared_repos` two shared repos
deriving one clone folder ([manifest-guards.md](../lifecycle/manifest-guards.md), and the
shared-repo half above). Their *shape* is the separate question, checked at three seams: the
home-overlay dirname an author writes ([home-and-overlays.md](home-and-overlays.md)), the clone
folder a shared repo's url is slugged into, and the kubeconfig `catalogKey` a deployment declares.

Beside them sits one volume per configured kubeconfig entry, each named after that entry's
`catalogKey` **verbatim** — the deployment's own name rather than a derived one, which is why the
config load is where both a repeated key and a key that is no legal volume name are refused. It is
the same `DNS1123_LABEL` shape the overlay derivation is checked against
([config-model.md](../config/config-model.md),
[secrets-and-kubeconfig.md](secrets-and-kubeconfig.md)).
