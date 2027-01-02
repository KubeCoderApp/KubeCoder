# Shared home storage

Every env pod mounts **one durable home** on the share (D061). There is no per-env home and no sync
subsystem: the home is a single directory on a single node's storage, which fits the shape KubeCoder
is built for — many shells, one machine.

The home lives at `<zfs>/system/home` and every env pod `hostPath`-mounts it at `/home/<user>` —
`ubuntu`, uid 1000 by default, which is also the pod's `runAsUser` and `fsGroup`
(`controllerConfig.storage.homeUser` / `homeUid`).

## Who reaches the share, and how much of it (D034)

The controller mounts the **whole** share, at `/zfs`, and owns the tree — it is the only component
that sees the share root
([storage-and-metadata.md](../../controller/docs/state/storage-and-metadata.md), which is also where
the per-project `<slug>/envs/<hash>` nesting of D122 is described).

KubeCoder runs no other pod on the whole share. What a deployment adds of its own, such as a backup
job for `~/.claude`, sees what the deployment mounts into it.

An env pod gets no PVC and no share root. It `hostPath`-mounts exactly what it is handed: the shared
home, its own env folder's subdirectories, and — when its project declares a shared repo — that
project's clone. Everything sensitive that is *not* the home therefore stays off the low-trust env
pod by construction rather than by a check.

What bounds the share's size is a **quota on the filesystem** that the deployment sets (D052). Where
the share is behind a PersistentVolume, its `size` is Kubernetes capacity accounting only.

## What sharing one home means

Anything not covered by an overlay resolves in the shared home and is therefore visible to every
environment at once: `~/.claude`, `~/.claude.json`, `.vscode-cli-shared`, `.vscode-server-shared`,
the shell dotfiles, and the git identity and credentials. Which paths are overlaid away from it, and
how that list is derived, is [home-and-overlays.md](../../controller/docs/kubernetes/home-and-overlays.md).

These consequences are load-bearing:

- **`~/.gitconfig` and `~/.git-credentials` are shared across every env by intent.** One identity is
  configured once and every environment has it. The accepted cost is cross-env credential visibility
  and a small git-lock contention window when several envs start at the same moment.
- **`~/.claude.json` is one file that concurrent envs write.** The worker's writes are lock-gated,
  atomic and merge-only-its-own-keys, so they interoperate with Claude Code's own directory lock
  rather than clobber it (D138) —
  [claude-json-write-discipline.md](../../worker/docs/setup/claude-json-write-discipline.md).
- **`~/.claude/.credentials.json` is one Claude sign-in for the whole fleet.** Every `claude` reads
  and refreshes that file, and Anthropic's refresh token is single-use and rotates at each refresh.
  Two environments that refresh at the same moment can therefore race for it, and a **copy** of the
  file is worse: two files backing one token family invalidate each other at the next refresh, and
  the reuse can revoke the family and sign everybody out. Sign in with a fresh `/login` inside an
  environment; never copy the file to or from one. The controller reads it for the subscription's
  usage and never refreshes it ([usage.md](../../controller/docs/surfaces/usage.md)).
- **The Claude account's connectors come along into every environment.** A session anywhere runs as
  that one account and fetches the claude.ai connectors enabled on it, so whatever is connected there is
  a tool in every agent's hands. `disableClaudeAiConnectors: true` in the shared `.claude/settings.json`
  turns that off for the whole deployment at once, and changes nothing on claude.ai.
- **Two VS Code files live here on purpose, not by fall-through.** The tunnel login
  (`.vscode-cli-shared/token.json`) and the Machine-level editor settings
  (`.vscode-server-shared/Machine-settings.json`) are each one fleet-wide file that a per-pod symlink
  points at, because the dirs the tools would otherwise write them into are per-env overlays. Doing
  it once means doing it for every environment there will ever be. The settings link is established
  on every env pod, the login link where a tunnel starts —
  [vscode-machine-settings.md](../../worker/docs/vscode-machine-settings.md).
- **An overlay's mountpoint is itself a shared directory.** A per-env overlay is mounted at
  `$HOME/<dir>` *over* this home, so the directory it mounts onto lives here and every env sees it —
  the controller provisions it ahead of the pod
  ([shared-home-provisioning.md](../../controller/docs/state/shared-home-provisioning.md)). An env
  that does not declare that overlay finds an ordinary writable directory at the path, backed by the
  share rather than by anyone's overlay: writing into it there writes into the shared home.
- **Fall-through is the default.** A path that no tier claims is shared, not per-env. A tool cache
  that nothing declares as an overlay silently becomes cross-env state, which is why the toolchain
  that owns a tool declares that tool's cache, and the profile the dev image's, rather than leaving
  it to fall through.

[Operator Agent Skills](operator-skills.md) reach an env through this tier too.

## What is deliberately kept out

- **The per-env Claude preamble** (D137) — the `CLAUDE.md` rendered into each env pod. It is per-env
  by nature (it carries that env's GitHub level, the kubeconfig files granted to it and whether it
  holds fleet reach), and a shared file cannot be per-env, so it renders to
  `/etc/claude-code/CLAUDE.md` on a per-pod, unshared mount and is never visible to another
  environment. An init container renders it before the dev container starts, and the dev container
  mounts the directory read-only, so a session cannot rewrite the policy it runs under
  ([home-and-overlays.md](../../controller/docs/kubernetes/home-and-overlays.md)).
- **The `fleetAdmin` MCP registration** — `/etc/claude-code/fleet-mcp.json`, written into that same
  per-pod directory in a granted environment and absent everywhere else
  ([fleet-admin.md](fleet-admin.md)). Per-env for the preamble's reason, and it names a pod variable
  the shared home could not resolve.
- **The worker's three Claude hook registrations** (D235) and the two hook scripts they run,
  `record_session.sh` and `signal_activity.sh` — they render into that same per-pod
  `/etc/claude-code`, which is Claude Code's managed-settings scope as well as its memory path. What
  keeps the registrations out is not per-env-ness this time: one written into the shared
  `~/.claude/settings.json` would reach every environment at once and stand between the operator and
  their own hooks, while managed-scope hooks merge additively with theirs
  ([../../worker/docs/setup/claude-launch.md](../../worker/docs/setup/claude-launch.md)). The
  scripts sit beside them so that what a managed hook runs is as far out of a session's reach as the
  registration itself. `~/.claude` itself — its `settings.json`, into which the worker merges one
  flag — stays shared.
- **`~/.local`** (D075) — a Kubernetes ImageVolume mounting the local-home image's root, distributed
  by the kubelet. It is image content per pod, not home content.
- **`~/.kube`** — a per-pod `emptyDir`, so the projected kubeconfig files land in a directory built
  with the pod rather than on the share. Fall-through here would be actively wrong: the kubelet's
  per-file `subPath` mounts leave root-owned stubs behind, and on a shared home one env's write grant
  would leave a file every other env still sees
  ([home-and-overlays.md](../../controller/docs/kubernetes/home-and-overlays.md#kube-is-fresh-every-start-so-the-kubeconfigs-land-in-a-clean-dir)).

## No archival

There is **no history archival** of an env's home or work. Deleting an env removes its pod, its env
storage, its LB IP and its DNS name, and keeps the shared home — which is exactly what the bot's
delete confirmation tells the operator. The durable thing is the one shared home, not a per-env
snapshot history.
