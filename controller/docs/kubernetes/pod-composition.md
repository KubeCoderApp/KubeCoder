# Pod composition

`PodComposer` (`podcomposer.py`) is the pure function from `(env-id, repo, manifest, control token)` +
controller config to the Kubernetes objects the controller applies for an environment: the env
ConfigMap, the per-env control-token Secret, the env-tier LoadBalancer Service, the per-port
HTTPS-offload front Services ([https-offload.md](https-offload.md)), the env Pod, and the per-env exec
RBAC trio ([exec-rbac.md](exec-rbac.md)). Secrets and kubeconfig projection are in
[secrets-and-kubeconfig.md](secrets-and-kubeconfig.md).

## The env ConfigMap is the worker input contract

The ConfigMap holds the worker's mounted `env.json` (`WorkerEnvConfig`, D003) — env-id, cwd, github
level, the code-tunnel config, preamble facts, packages, the setup commands, the effective
kube-write grants, and the control port. This is the declarative half of the controller→worker
contract; the HTTP control API is the other half.

## The Pod

The dev container is the profile's raw Kubernetes container spec (D030) with the controller filling in
`args` (the worker entrypoint), `env`, `ports` (the control port + the manifest's app ports), a
`/readyz` readiness probe on the control port, and volume mounts. It runs as the configured home uid
(`runAsUser`/`runAsGroup`/`fsGroup`), with the storage + performance node affinity and the performance
toleration stamped on ([node-placement](../../../docs/platform/node-placement.md), D050). The dev
container's `env` includes `HOME`, the projected `TZ`, a `PATH` that prepends the worker bundle dir
(so `cexec` resolves), the downward-API `POD_NAME` (so `cexec` knows which pod to exec into), the env
id and control-port/work-root pointers, and the VS Code tunnel data-dir vars.

The init containers run in order: the catalog **service sidecars** (D029, native `restartPolicy:
Always`), the manifest **tool sidecars** (D078 — see below), a **home-seed** init, and the
**worker-app** init that copies the single static worker binary into a shared `emptyDir` and stages a
`cexec` symlink beside it.

## The shared home and its overlays

The env home is the single shared ZFS home mounted at `/home/<user>` on every env pod
([shared-home](../../../docs/platform/shared-home.md), D061), split into three tiers the composer
layers as overlays (D096):

- **Shared** — the ZFS home itself; anything not overlaid resolves here (`~/.claude`, `~/.claude.json`,
  `.vscode-cli-shared`, the git identity/credentials — kept shared by intent). The shell dotfiles are
  copied from the image into the shared home at start (Kubernetes can't mount-overlay a single file).
- **Per-pod ephemeral** (`emptyDir`) — `.npm-global` (the one image-seeded overlay the home-seed init
  still copies) and `.vscode-cli-data` (the tunnel's per-pod working copy — it can't tolerate
  concurrent writers). `.local` is a Kubernetes **ImageVolume** mounting the local-home image's root at
  `$HOME/.local` (the kubelet distributes it, where `.local/bin/claude` lives — D075), not seeded.
- **Per-env persistent** (`hostPath`) — the system list `.cache`/`.npm`/`.vscode-cli-servers`/
  `.vscode-server`/`.vscode-remote-containers` unioned-and-deduplicated with the manifest's
  `homeOverlays` (`persistent_overlay_dirs`), each backed by a durable per-env dir at
  `<env-id>/home/<dir>`, mounted at `$HOME/<dir>`, starting empty and surviving a restart. The same
  list drives both the pod volumes/mounts and the host-side mkdir+chown (`storage.ensure_env`), so they
  can't drift. `.cache`/`.npm` live here now — the home-seed init no longer seeds them. A `homeOverlays`
  entry is rejected (`ManifestInvalid` → sync `422` / create `environment.error`) if it collides with a
  non-persistent tier (`.npm-global`/`.vscode-cli-data`/`.local`) or derives an invalid DNS-1123 volume
  name (`home-<dir>`).

## Sidecars

Catalog **service sidecars** are raw Kubernetes container specs from the config (D029); an enabled
service with a `dataPath` hostPath-mounts its env subfolder (at `<env-id>/sidecars/<subfolder>` on the
share — the in-container `dataPath` is unchanged, D096) so its data survives a restart, and the catalog
ships Postgres/OpenSearch/MinIO/RabbitMQ with per-env persistence via `dataPath` (D065 — the catalog
*shape* is [config-model.md](../config/config-model.md)). Manifest **tool sidecars** (D078)
are native sidecars named by the tool name, mounting only the shared `work` + `home` volumes (not the
dev container's overlays), inheriting the pod-level uid; their keep-alive defaults and required memory
limit are enforced at the contract layer and pass through verbatim. The composer rejects a tool name
that collides with a controller-emitted container name, and rejects colliding emitted Service port
names (the `tcp/udp` split and `<service>-<port>` names the manifest schema can't see).
