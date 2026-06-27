# Shared home storage

Every env pod shares **one durable ZFS home** (D061). There is no per-env home, no CephFS, and no
history archival — the storage model matches the single-node, "one box, many shells" reality of the
homelab.

## One home, shared

A single ZFS dataset provides the durable home (`/home/<user>`) mounted into every env pod. Choosing
one shared ZFS home over per-env volumes (and over the earlier CephFS direction) removes two sync
subsystems and a CephFS dependency, and fits how the operator actually works: many environments, one
machine, one home.

- **Only the controller mounts the durable share** (D034). Env pods receive the home but are not
  given the broader sensitive shares — keeping those off the low-trust env pod.
- An env's working files live under its own folder keyed by `env-id` (see
  [no-database.md](../conventions/no-database.md) for the key); the home is the durable, shared part.

### Three home tiers

The single `/home/<user>` mount is split into three tiers (D096); the controller composes them as
overlays on the env pod and provisions their on-share backing (see the controller's
[storage layout](../../controller/docs/state/storage-and-metadata.md) and
[pod composition](../../controller/docs/kubernetes/pod-composition.md) docs):

- **Shared** — the one ZFS home itself. Anything not overlaid resolves here: `~/.claude`,
  `~/.claude.json` (the operator's MCP config), `.vscode-cli-shared`, the shell dotfiles, and the
  git identity/credentials. **`~/.gitconfig` and `~/.git-credentials` are deliberately shared across
  every env** — an operator-accepted trade-off (cross-env credential visibility, and a small startup
  git-lock contention window), not an oversight. A future reader should not "fix" it.
- **Per-pod ephemeral** (`emptyDir`) — `.npm-global` (image-seeded so an image bump takes effect)
  and `.vscode-cli-data` (the VS Code tunnel's per-pod working copy). `.local` is a Kubernetes
  ImageVolume mounting the local-home image's root directly — distributed by the kubelet, not seeded.
- **Per-env persistent** (`hostPath` under `<env-id>/home/<dir>`) — a controller system list
  (`.cache`, `.npm`, `.vscode-cli-servers`, `.vscode-server`, `.vscode-remote-containers`) unioned and
  deduplicated with the manifest's `homeOverlays`. Each is durable per-env host storage (like the work
  tree), **starts empty** (never image-seeded — the dev image no longer bakes content into `.cache`/
  `.npm`), and survives a pod restart / stop→start. A repo author extends this tier with the
  `homeOverlays` manifest key; the controller rejects an entry that collides with a non-persistent
  tier or whose derived volume name isn't a valid Kubernetes label.

## No archival

There is **no history archival** of an env's home or work. A deleted env's storage is removed (see
the bot's delete-confirm copy, which states this to the operator). The durable thing is the shared
home, not a per-env snapshot history.
