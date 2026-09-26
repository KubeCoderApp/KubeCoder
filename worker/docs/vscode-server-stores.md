# VS Code server stores — the pod-start prune (D278)

An env holds two VS Code server stores, both per-env persistent overlays
([home-and-overlays.md](../../controller/docs/kubernetes/home-and-overlays.md)):

- `~/.vscode-server` — a Remote-SSH client downloads its server trees into `cli/servers/` and a
  `code-<commit>` CLI binary per commit at the top level. The VS Code agent host that client brings
  up runs its own server, the latest stable release, out of the same `cli/servers`.
- `~/.vscode-cli-servers` — mounted for every env, and made the tunnel CLI's own servers dir by the
  `retain-vscode-server` step while the tunnel is on ([capabilities/code-tunnel.md](capabilities/code-tunnel.md)).

The VS Code CLI does not keep either store bounded — abandoned staging trees and trees its own
`lru.json` no longer lists stay on disk — so each store grows by a few hundred MB with every VS Code
release. `vscodeext.PruneStores` trims both, once per pod start.

## What a pruned servers dir keeps

The prune works on `~/.vscode-server/cli/servers` always, and on `~/.vscode-cli-servers` (a servers
dir at its root) while the tunnel is on. Each keeps at most three server trees:

- **the two most recently run** (`keepRecent`). Run-recency is the newest mtime among the tree
  directory, its `log.txt` and its `pid.txt`, which a client's server writes on every start;
  `lru.json` cannot rank those, because the CLI moves a reused server in it only on download. Ties
  break by name.
- **the tree `lru.json` names first**, when it is on disk. The agent host's server writes no
  `log.txt` or `pid.txt`, so its mtime is its download time, but resolving its server moves it to the
  front of `lru.json`.

Every other server tree is deleted. A server tree is a directory named `<quality>-<40-hex commit>`
(`treeName`); anything else in the dir — `.locks/`, a symlink, an unrecognised entry — is left alone.

**Staging trees.** `<name>.staging` (CLIs before 1.137) and `<name>.staging-<uuid>` (1.137 on) are
downloads in flight or abandoned, and nothing can be downloading at pod start, so each staging
directory whose `<name>` is a well-formed tree name is deleted and is never a kept tree. `stagedTree`
is the one staging test, shared with the extension installer ([vscode-extension.md](vscode-extension.md)).

**`lru.json`** is rewritten to exactly the kept trees in the CLI's own order: the existing list
filtered to them, then any kept tree it lacks, most recently run first. It is written only when that
list differs, so a store already within the rule keeps its file byte for byte. An absent `lru.json`
is not created, and one that is not a JSON list of names is left as it is and reported as a failure —
it is an undocumented CLI internal.

**CLI binaries.** A regular file `~/.vscode-server/code-<40 hex>` is deleted when no kept tree of
`cli/servers` has its commit. A missing `cli/servers` keeps no tree, so every binary goes; an
unreadable one leaves them all.

## The tunnel store while the tunnel is off

With `cfg.TunnelEnabled()` false nothing runs a server out of `~/.vscode-cli-servers`, so the prune
empties it — every entry deleted, a symlink without its target — and leaves the directory, an overlay
mount point. The path is `<home>/.vscode-cli-servers` joined directly, not `cfg.VscodeServerDir()`,
which is empty when the per-pod CLI data dir is unset.

## When it runs

`run()` calls it through `pruneVscodeStores`, synchronously, before sshd, the setup chain and the
extension installer start ([startup-and-lifecycle.md](startup-and-lifecycle.md)). It is not a
`BuildSteps` step: steps run on their own goroutine, unordered against sshd, so a step could still
be deleting when a Remote-SSH client — or the tunnel, once `retain-vscode-server` has run — starts a
server out of the store. Each store is private to its env, so before those start nothing can be
running from it and the prune needs no liveness check. Environments restart often; there is no
in-pod sweep.

Every failure — an unreadable dir, a deletion, the `lru.json` read or write — is collected and the
prune carries on past it. `pruneVscodeStores` logs the joined error as `failed to prune the VS Code
server stores` and startup goes on. Each deletion logs `removed from a VS Code server store` with its
path, and a rewrite logs `rewrote a VS Code server store's lru.json to its kept trees`.
