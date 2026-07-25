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

## The dev container's exclusive mounts

Seven mounts no other container gets, in the order the composer emits them:

| Mount | Volume | Why it is dev-only |
| --- | --- | --- |
| `/opt/kubecoder` (read-only) | worker ImageVolume | the worker binary ([worker-delivery.md](worker-delivery.md), D121) |
| `/etc/kubecoder` | the env ConfigMap | the worker input contract ([env-configmap.md](env-configmap.md), D003) |
| `/work` | `work` hostPath | the source tree; sidecars mount the same volume, this is the base |
| `/var/lib/kubecoder-worker` | `state` hostPath | worker-private durable state (D099) |
| `/run/kubecoder` (writable) | per-pod `emptyDir` | the worker writes `env-name` here (D113) |
| `/etc/claude-code` | per-pod `emptyDir` | the rendered Claude preamble (D137) |
| the standard service-account path (read-only) | projected volume | the in-cluster credential (D136) |

`/work` and `/run/kubecoder` are shared onward: every tool sidecar mounts `/work` identically and
`/run/kubecoder` **read-only**, so the dev container's worker stays the single writer of the env-name
file while a tool prompt can still read it. `state`, `/etc/kubecoder`, `/etc/claude-code` and the
worker ImageVolume reach nothing else.

`/run/kubecoder` exists because `/run` is root-owned `0755` and the dev container is non-root, so the
worker cannot create a path there directly. It is not a home overlay — the path is outside `$HOME` —
so it is a standalone `emptyDir` plus a fixed-literal mount, the same shape `/etc/claude-code` uses.

## Shared runtime scratch

Two plain `emptyDir`s — `/tmp` and `/run/user/<home_uid>` — are mounted at identical paths into the
dev container **and** every tool sidecar (D117), so a unix socket, an X or wayland socket, or a build
artefact created in one is reachable from the other. They need no mode and no init `chmod` because
every container runs as the home uid under `fsGroup`, and they are **mounts only**: no `TMPDIR` or
`XDG_RUNTIME_DIR` is set, since propagating environment into a `cexec` session is the worker's
mirror's job. Service sidecars and run-to-completion inits get neither.

## Service data

An enabled catalog service that declares a `dataPath` hostPath-mounts its own subfolder at
`<env root>/sidecars/<subfolder>` (D096) into its sidecar, at the in-container path the catalog names,
so the service's data outlives a restart. Only that sidecar mounts it; the catalog shape is
[catalogs.md](../config/catalogs.md).

## Shared-repo overmounts (D122)

A manifest extra repo marked `shared: true` is cloned once per **project** at
`<zfsHostPath>/<slug>/repos/<repo-slug>` — a sibling of `envs/`, not under any env's `work/` — and
hostPath-mounted into the **dev container** at `/work/<path>`, an overmount on top of the per-env
`work` volume. Every env of the project then sees one working tree at the path the manifest chose. An
ordinary extra clones in place under `work/<path>` and gets no overmount.

`<repo-slug>` comes from `gitclient.repo_slug`, the same derivation the clone side uses, so the mount
source is exactly the folder the controller populated; the clone is fully populated before the pod
that mounts it starts. The volume is named `sharedrepo-<repo-slug>` — deliberately not a `shared-`
prefix, which would false-match the `shared-tmp` runtime volume in any name-based classification.

`validate_shared_repos` runs at the compose seam, before any of those reads, and raises
`ManifestInvalid` (sync `422` / create `environment.error`) for an unparseable url, a derived slug
that is not a valid DNS-1123 label, or two shared repos deriving one clone folder. A duplicate mount
`path` is already rejected across *all* repos by the manifest contract, which is strictly broader.

Because a shared repo changes the pod's **mount set**, an add, remove or toggle is restart-required:
the composer stamps the sorted `"<mount path>=<repo-slug>"` pairs on the pod annotation
`kubecoder.local/shared-repos`, which the restart fingerprint reads order-independently as its
`shared_repos` member — an ordinary extra-repo change still yields no delta
([sync.md](../lifecycle/sync.md)). The clone, GC and dead-weight model behind the pool is
[shared-repos.md](../state/shared-repos.md).

## The in-cluster credential reaches the dev container alone (D136)

`automountServiceAccountToken: false` on the pod means the kubelet injects the env
ServiceAccount's token into **no** container. That matters because the per-env Role grants `create
pods/exec` on this very pod ([exec-rbac.md](exec-rbac.md)): a token in a service, tool, kaniko or
samba sidecar would let a compromised sidecar exec into the dev container and read exactly the
secrets composition withholds from it.

The credential instead rides one **projected** volume with three sources — the kubelet-issued
`serviceAccountToken` (auto-rotated, default audience, no `expirationSeconds` override), the cluster
root-CA ConfigMap `kube-root-ca.crt` key `ca.crt`, and `metadata.namespace` via the downward API —
landing the three files `token`, `ca.crt` and `namespace` that the standard path is expected to hold,
mounted read-only at that path on the dev container only. That is what the dev container's `cexec`
reads, via `rest.InClusterConfig()` plus an explicit namespace-file read. The pod keeps its per-env
identity through `serviceAccountName`; only the *delivery* narrows. No `defaultMode` is set: the
projected default leaves the files world-readable and the pod's `fsGroup` also group-owns them, so
the non-root dev container reads all three either way. The wider posture is
[pod-internal-trust.md](../../../docs/platform/pod-internal-trust.md).

## Volume names are disjoint by construction

The fixed names (`worker`, `env-config`, `work`, `state`, `run-kubecoder`, `etc-claude-code`,
`home`, `sa-token`, `shared-tmp`, `run-user`, `samba-config`, the three kubeconfig keys) and the
derived prefixes (`home-`, `svc-`, `shm-`, `sharedrepo-`, and `busybox-`/`build-script-` for an
isolated build tool) cannot collide, because each derived name is built from an already-unique
service name, container name, overlay dirname or repo slug. No admission guard is needed for them —
only the home-overlay derivation, whose input is author-supplied, is validated
([home-and-overlays.md](home-and-overlays.md)).
