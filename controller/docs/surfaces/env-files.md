# Env files — an environment's `/work`, read and written off the share (D288)

The env file routes — `GET`/`PUT`/`DELETE …/file`, `GET …/files` and `GET …/files/find` — are the
controller's own answer, not a proxy. `FileService` (`file_service.py`) reaches the files on the
env-storage share the controller mounts, through `pod_paths.py`'s `PodView`, and never calls the
worker or touches the pod. The routes run its blocking calls off the event loop and hold no disk
access themselves (D043). The wire shape, every refusal and the caps are the contract's
([controller-api.md § Files](../../../docs/api/controller-api.md#files-per-environment--the-envs-work-straight-off-the-share));
this doc is how the controller keeps those promises.

## Straight off the share, `/work` only (D288)

A file is addressed by env id and the absolute path a process in the env's dev container would
use, and only `/work` is reachable. The answer always comes off the disk, never through the worker:

- **A stopped env answers like a running one.** Most environments are stopped most of the time, and
  a client that registered a file by the path an agent wrote it at reads and rewrites it while the
  env is parked, with no pod to ask.
- **The path means what it meant in the pod.** The view is built from the same derivation the pod's
  mounts come from (below), so a path an agent named in its session is the file the client reaches.
- **Nothing outside the pod's `/work` is in reach.** The shared home, the env's `state/` (D099 holds:
  nothing is written there), `sidecars/`, `metadata.json` and other environments sit beside `work/`
  on the share, and no spelling of a path reaches them.

The routes are operator-only: any named client — the bot, the MCP adapter's client, an enrolled
machine — is admitted, and the in-pod self-action token is refused, so `WHITELIST_SELF_ACTIONS` is
unchanged ([auth.md](../architecture/auth.md)).

## The pod's view

`pod_view` builds a `PodView` from the mounts the pod gets over `/work`: the env's `work/` folder
(`StorageManager.work_dir`) at `podcomposer.WORK_MOUNT_PATH`, and each shared repo (D122) at
`podcomposer.shared_repo_mount_path` over its clone (`StorageManager.shared_repo_dir`). The shared
set comes from `podcomposer.normalized_shared_repos`, the function pod composition itself uses, so
the view and the pod's mounts cannot drift; `test_pod_paths.py`'s
`test_every_work_mount_of_the_composed_dev_container_maps_onto_its_volume` composes a pod and maps
each dev-container `/work…` mount onto its hostPath to prove it. Where mounts nest, the deepest wins. A
directory that does not exist on the share but holds a mount point reads as a directory, because the
container runtime creates it to mount over, and a mount point lists over a same-named entry of
`work/`.

The shared set is read off the env's on-disk manifest the way the `Environment` projection reads it
(`EnvironmentStore._load_manifest`): none in recovery mode (D205), whose pod mounts none; none when
the file is absent; and, when it is present but invalid, unknown — `SharedReposUnknown`, a
`409 conflict` on every call, never a guess. A manifest edited after the pod came up is followed as
edited (D045), so for a running env whose shared repos changed the view is the one its next pod
gets.

## Two phases: resolve, then open without following

The controller runs as root over the whole share, so a path has to stay inside the directories it
maps to at the moment it is used, not only when it is checked.

- **`PodView.resolve`** walks the path with `lstat` on host paths and follows links in **pod-path
  space**: an absolute target is itself a pod path, mapped through the same view (so a link may cross
  into or out of a shared mount), and a relative one resolves against the link's own pod directory.
  A resolution that leaves `/work` is `OutsideWork` (`403 path-outside-work`); more than 40 links is
  `LinkLoop` (`409 conflict`). It yields a link-free pod path and what is at it.
- **`PodView.open`** then walks that path down from its mount's root one component at a time,
  relative to the parent's descriptor, with `O_NOFOLLOW`. A link or non-directory a running pod
  swapped in after the resolution fails with `ELOOP`/`ENOTDIR`, which is `PathChanged` — a retryable
  `409 conflict` — rather than a path carried outside. `StorageManager._bounded_rmtree`'s
  `resolve()`-based guard (storage requirement G11) is the same idea for teardown.

A read opens the last component `O_PATH` and types it with `fstat`: a FIFO, a socket or a device node
is `not-a-file` without the open that would block on it. The file is then opened through
`/proc/self/fd/N`, so the bytes read are the inode that was typed. The 16 MiB cap (`MAX_FILE_BYTES`)
holds on `st_size` and again on the bytes actually read, because a file can grow under a running
pod. A directory entry whose name is not UTF-8 is left out of a listing and a find: it cannot be
named in a request or a JSON reply.

## Find

`path_glob.py`'s `PathGlob` compiles gitblit's glob syntax (`*`, `**`, `?`, `{a,b}`; anything else is
a `GlobSyntaxError` naming it) into a nondeterministic automaton the walk advances one entry name at
a time. A directory is entered only when its state set after `<dir>/` is not empty — a match can
still lie under it — and a pattern whose states after `/work/` are empty can match nothing, a
`403 path-outside-work`. The walk never follows a link to a directory and passes over a directory
it could not open; both count in `skipped`. It examines at most `FIND_ENTRY_BOUND` (100,000) entries,
so one broad pattern cannot tie the controller up; past that it stops, says `truncated`, and counts
the directories it left unentered in `skipped`.

## Writes and deletes

Both hold the env's tree on the lifecycle gate for their duration (`EnvironmentService.hold_tree`,
[gate.md § File ops](../lifecycle/gate.md#file-ops-the-tree-held-against-the-controllers-own-work)):
refused while a bring-up or teardown is outstanding, and holding off one scheduled meanwhile. The
env's record is read before the hold, so an unknown env is a `404` that leaves no gate entry behind,
and read again under it, so an env whose delete was accepted is refused. Reads take no hold.

Each also holds the path it names, so the controller's writes and deletes on one file take turns
(`_PathLocks`, an in-process lock per host path; one controller replica, D141, makes that enough). A
call resolves its path, takes the lock on where that lies on the share — so the envs that mount one
shared repo take turns on its files too — and resolves it again under the lock, so it acts on what
the call before it left; a path that resolves elsewhere by then, a link on it removed meanwhile, is
a `409 conflict`. A write holds the lock from its expected-hash check through the rename, a delete
through the unlink. The pod takes no such lock: against it an expected hash stays best-effort.

A **write** checks the size first, then resolves the path following a final link, so a link is
written through to its target and stays in place.

- **An existing file** is opened as a read opens it, checked against `expectedSha256` when one is
  given, and keeps its mode.
- **A missing file** may need parent directories. `PodView.absent_dirs` names every directory the
  write would create, and the write is refused if one of them, or the file itself, is a folder
  bring-up clones into: the primary checkout, each per-env repo at `work/<path>` and each shared
  repo's clone, as the on-disk manifest declares them (the primary alone when the manifest is absent
  or invalid). `GitClient.clone_if_absent` takes a folder without `.git` for an absent checkout and
  clones into it, and the clone fails on a folder that is not empty, so a file written there would
  fail the env's next bring-up. `PodView.make_dirs` then creates the parents with the same
  descriptor walk as `open` — `0755`, owned by `storage.homeUid` — and never creates a mount's root.
- **The replace** writes a temporary `.kubecoder-write-<hex>` file (`O_EXCL`) in the parent
  directory's descriptor, sets its owner to `storage.homeUid` and its mode (`0644` for a new file),
  and renames it over the target, so a reader sees the old bytes or the new (storage requirement
  G3). Any failure unlinks the temporary file. The controller runs as root, the same ground
  `chown_env_work` stands on.

A **delete** resolves the path without following a final link, so a link is removed itself, and
unlinks the entry through its parent's descriptor. A directory — a mount point and `/work` itself
included — is `not-a-file`: nothing is ever removed recursively.
