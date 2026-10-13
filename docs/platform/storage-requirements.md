# Storage requirements — what the share and the shared home need from a filesystem

KubeCoder's durable state is a directory tree on one node's filesystem ([no
database](../conventions/no-database.md), D019/D046). What the product requires of that filesystem is
a set of POSIX **guarantees**, not a storage product: any local storage meeting G1–G11 works. ZFS is
the operator's implementation ([homelab-implementation.md](homelab-implementation.md)), and no code
here uses a ZFS feature.

What lives on the share and how the home tiers resolve is [shared-home.md](shared-home.md) and
[storage-and-metadata.md](../../controller/docs/state/storage-and-metadata.md); this page is about
the filesystem underneath them.

## The guarantees

| # | Guarantee | Where relied on | Portability note |
| --- | --- | --- | --- |
| G1 | `mkdir` is atomic and fails `EEXIST` — the **only** mutex in the product | `worker/internal/setup/claudeconfig.go`'s `acquireClaudeLock` | Universal on local POSIX, and atomic on NFS too |
| G2 | `mtime` is coherent within a 10 s window, so a stale lock dir can be taken over | `claudeconfig.go`'s `claudeLockStale`, `acquireClaudeLock`, `lockStale` | Needs one clock; a client-cached network FS can miss the window |
| G3 | Same-directory `rename` atomically replaces — the **universal write primitive** | Go `claudeconfig.go`'s `atomicWriteJSON`, `session/registry.go`'s `WriteRegistry`, `capability/sshd.go`'s `writeSecret`, `envname/envname.go`'s `Write`; Python `metadata.py`'s `_atomic_write`, `ssh_identity.py`'s `_atomic_write`, `_write_private`, `client_credentials.py`'s `ClientCredentialStore._persist`, `notification_cursors.py`'s `NotificationCursorStore.record`, `file_service.py`'s `FileService._replace` | POSIX-guaranteed within one filesystem |
| G4 | Data is ordered before the rename across a crash | **One `Sync` exists in the whole codebase** — `claudeconfig.go`'s `writeTempFile`, on that one temp file — and no directory is ever fsynced | The sharpest assumption here. ZFS and ext4 `data=ordered` give it; a filesystem that reorders would surface as a zero-length file after an unclean node stop |
| G5 | POSIX uid/gid ownership, settable by root, symlinks not followed | `storage.py`'s `StorageManager.chown_shared_repo`, `_chown_state_tree`, `chown_env_work`, `_chown_to_home_uid`; `file_service.py`'s `FileService._replace` and `pod_paths.py`'s `PodView.make_dirs` (`fchown` on a descriptor) | Rules out CIFS and root-squashed NFS |
| G6 | `lstat` distinguishes a symlink from a directory, and `st_uid` is readable | `storage.py`'s `StorageManager._reown_stub_mountpoints`; `pod_paths.py`'s `PodView.resolve` (the symlink half) | Rules out any FS that flattens symlinks or synthesises ownership |
| G7 | Symlinks can be created, read back and replaced | `worker/internal/setup/vscodesettings.go`'s `LinkSharedMachineSettings`, `capability/codetunnel.go`'s `CodeTunnel.linkSharedAuth`, `RetainServer` | — |
| G8 | Mode bits are honoured at create time | `ssh_identity.py`'s `_write_private` (`0o600` via `os.open`), `worker/internal/setup/github.go`'s `WireGithubAuth` | An FS that ignores modes leaks the SSH host key and the git credential file |
| G9 | **One coherent filesystem instance** is seen by the controller and every env pod | `dead_weight.py`'s `DeadWeightDetector._detect`; the tunnel-reclaim sidecar reads `system/home/.vscode-cli-shared/token.json` through the PVC while env pods write it through hostPath ([controller-pod-containers.md](controller-pod-containers.md)) | The hard one — it forbids a per-pod copy, a sync layer or a union mount |
| G10 | A recursive walk with a per-inode `chown` is affordable once per bring-up | `storage.py`'s `StorageManager.chown_shared_repo`, `_chown_state_tree`, `chown_env_work` (`rglob("*")` over a shared clone, `state/` and `work/`) | Performance only; a high-latency FS makes env start slow, not wrong |
| G11 | `rmtree` is bounded by a `resolve()`-based escape guard | `storage.py`'s `StorageManager._bounded_rmtree` | Requires `realpath` to be truthful |

## What KubeCoder never uses

None of these appears anywhere in the product: `flock`/`fcntl`/`LOCK_EX`, hardlinks, extended
attributes, `mmap`, reflink/`FICLONE`/`copy_file_range`, `inotify`/`fsnotify`, and
`statvfs`/`disk_usage`. Two consequences are load-bearing:

- **No advisory locking anywhere** — G1's `mkdir` is the whole concurrency story, so a filesystem
  with no working lock protocol is not disqualified by that alone.
- **KubeCoder never measures free space.** The ZFS quota is set in Terraform and read by nothing
  here; an environment discovers a full pool as a write error, not as a check.

## What rides on the share through a subprocess

Three consumers write to the share without going through KubeCoder's own code, so they carry
filesystem assumptions the table above does not cover:

- **git.** The controller clones repos onto the share (`gitclient.py`'s `GitClient.clone_if_absent`) and the agent runs git in
  `/work` continuously. This is the largest consumer, and it uses `index.lock` via `O_EXCL`, rename
  and mode bits — the first of which the product itself never does.
- **Claude Code's own directory lock** in the shared `~/.claude`. The worker's writes are built to
  interoperate with it rather than replace it (D138,
  [claude-json-write-discipline.md](../../worker/docs/setup/claude-json-write-discipline.md)).
- **The VS Code server's state store**, written under the per-env `.vscode-server` overlay
  ([home-and-overlays.md](../../controller/docs/kubernetes/home-and-overlays.md)) — a different
  subtree of the same filesystem, not a different filesystem.

## No ZFS feature is used, and nothing else was rejected on semantics

There is **no `zfs` or `zpool` invocation anywhere in this repo**. The dataset, its quota and the
PersistentVolume are Terraform-owned and the product never reads them; `zfsHostPath` is a plain path
string to a directory.

Only two storage designs were rejected on filesystem *semantics*, both recorded in the specs repo's
handovers: **overlayfs**, because with one upper shared by N overlays each overlay's dentry cache is
invalidated only by its own writes — one env's `~/.gitconfig` write is invisible to another — and
because it writes `trusted.overlay.*` xattrs and whiteouts into the upper, violating G6; and **ZFS
native dedup**, because the DDT's RAM cost scales with block count and makes env teardown
pathologically slow. Nothing else has been evaluated against these guarantees — CephFS was once an
archival *sink* whose purpose disappeared (D034 → D061), and RBD and NFS were never assessed. Judge a
candidate against the table above rather than against a precedent that does not exist.

## The single-node coupling

Three separate things pin the deployment to one node. Two are storage; the third follows from them.

- **The controller mounts an RWO local PersistentVolume** whose `kubernetes.io/hostname` affinity is
  the placement decision — no `nodeSelector` is written anywhere
  ([node-placement.md](node-placement.md), D039/D050).
- **Env pods carry a `placement.nodeAffinity` stamp** from `controllerConfig`, because a hostPath
  pins nothing on its own. It is not optional even on a single node: with an empty `nodeAffinity`
  the label match yields no node and `CapacityService.target_node()` raises rather than defaulting
  to the only one (`capacity.py`'s `CapacityService.target_node`).
- **Admission is capped per node** by `nodes.<node>.maxEnvironments` (D140, `config.py`'s `NodeConfig.max_environments`, `ControllerConfig.nodes`), and
  the node it counts against is resolved from those same placement labels. A node with no entry
  refuses every create and start.

## How it is mounted today

The **controller** mounts the whole share through an RWO PVC that pre-binds the Terraform-owned PV by
`volumeName` (`/work/KubeCoderDeploy/chart/templates/zfs-pvc.yaml`'s `accessModes`, `volumeName`), at `/zfs`
(`controller-deployment.yaml`'s `zfs-share` volume mount). **Env pods get no PVC**: each mounts hostPath subtrees of the
same dataset, all `DirectoryOrCreate`, with **no `subPath` on any hostPath volume and no
`mountPropagation` anywhere** — the inventory is
[mounts.md](../../controller/docs/kubernetes/mounts.md). The controller runs as root and is the only
thing that creates tree entries and `chown`s them to `homeUid` (default 1000, `config.py`'s `StorageConfig.home_uid`), which
is also every env pod's `runAsUser` and `fsGroup` (`podcomposer.py`'s `PodComposer._pod`).

The shared home's chown is deliberately **top-directory-only** — it reconciles on every bring-up,
because a `DirectoryOrCreate` hostPath lets the kubelet create the dir `root:root` first, but it must
never recurse into the operator-seeded content the home holds (`storage.py`'s `StorageManager.ensure_system_home`).

## The PVC-instead-of-hostPath route

Replacing the env pods' hostPath mounts with PVCs is what would let a non-local storage class back
the share, and it is a real change rather than a values edit: it touches the storage config
(`config.py`'s `StorageConfig`), the layout derivation (`layout.py`), the composer's volume and mount builders
(`podcomposer.py`'s `PodComposer._volumes` and its `_*_mounts` builders — `_home_stack_mounts`, `_shared_repo_mounts`, `_shared_runtime_mounts`, `_sshd_mount`, `_image_builder_socket_mount`, `_host_path`), the env store, and the chart's storage block
and PVC template. Three hazards are structural, not incidental:

- **It needs RWX plus a per-pod `subPath`.** One RWO claim cannot serve the controller and several
  env pods, and without a `subPath` every env pod would mount the **share root** — which is exactly
  the confinement D034 buys by handing env pods subtrees only.
- **The kubelet's `fsGroup` recursive chown is the thing `storage.py` exists to avoid.** A
  PVC-backed volume on a pod that sets `fsGroup` gets its ownership rewritten recursively by the
  kubelet on every mount; the controller's own chown is non-recursive for the stated reason that a
  recursive one would re-own the operator's seeded credentials in the shared home.
- **A PVC auto-pins placement.** For a local volume the binding *is* the node choice, so the change
  removes the hostPath's freedom without removing the single-node coupling above — it relocates it.
