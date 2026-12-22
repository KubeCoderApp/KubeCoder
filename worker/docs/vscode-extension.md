# Shipping and installing the VS Code extension

The worker ships KubeCoder's VS Code extension and installs it into the VS Code servers a window on
the pod runs on, so that window can see the environment and reach its verbs (D095) — most
visibly, the already-restored Claude sessions coming back as terminal panels. This page is the
worker's side of the feature: packaging, delivery, resolution and the two installs. What the
extension then does is the [vscode-extension](../../vscode-extension/docs/index.md) subproject's.

## An image file, resolved at runtime — not Go-embedded

The packaged `.vsix` ships as the single file of its **own** `scratch` image
(`vscode-extension/Dockerfile`), carried at that image's root and mounted read-only as a second
ImageVolume — the `share` sibling of the binaries volume ([binary-modes.md](binary-modes.md)), so it
lands at `share/extension.vsix` relative to the worker's own directory. Splitting it out of the
binaries image is what keeps it off the tool sidecars, which mount those binaries but never install
an extension. There is no `//go:embed` of it, no committed sentinel and no runtime write — the only
two embeds in the module are the CLAUDE.md template and the MCP tool definitions.

`internal/vscodeext` resolves it as the **executable's sibling** `../share/extension.vsix`, computed
from `os.Executable()` behind an overridable seam so tests can drive it against a `t.TempDir()`
layout, and reports whether that path stats as a regular file. An `os.Executable()` failure reports
absent rather than crashing.

A composed env pod puts the file there; a dev `go build` does not, so `present` is false there. Both
install paths gate on that one bool.

## Three servers, two install paths

There are three VS Code servers a window can end up on — the tunnel's, a Remote-SSH client's and the
[web editor](capabilities/editor.md)'s — and only the tunnel's has an install hook.

**Over the tunnel**, the CLI owns the server, so the tunnel start path appends
`--install-extension <path>` to the `code tunnel` argv **only when the vsix is present** — absent
omits the flag entirely with a loud warning, so the flag and the file can never diverge
([capabilities/code-tunnel.md](capabilities/code-tunnel.md)).

**Over Remote-SSH and in the editor**, the server is downloaded by someone else — a Remote-SSH
*client* downloads its own into `~/.vscode-server`, the editor its release into the CLI data dir's
`serve-web/` on the first request it gets — and there is no such hook:
`remote.SSH.defaultExtensions` takes marketplace ids only. The two paths install into **disjoint
server trees**: the tunnel's servers live under the per-pod CLI data dir's `servers` (redirected to
`~/.vscode-cli-servers`), so the globs below can never select one. What is *not* disjoint is where
an installed extension ends up — `~/.vscode-server/extensions/` is one shared per-home directory
every server under that home reads, the editor's included, since it runs with no `--server-data-dir`
of its own — so a copy installed through any of the three is the same files. So
`vscodeext.Installer` waits instead: every 30s (`InstallInterval`) it looks under two roots until one
holds a server — `~/.vscode-server`, for both Remote server layouts
(`cli/servers/*/server/bin/code-server` and the legacy `bin/*/bin/code-server`), then the editor's
`serve-web/`, for `<commit>/bin/code-server` — runs that server's own `code-server
--install-extension <vsix> --force`, and returns. The editor's root is looked in only where the CLI
data dir is set (`cfg.ServeWebDir()`). It globs once before its first tick, so a pod that comes back to a
server the home tier kept does not wait out an interval; it runs off the readiness path — an env is
Ready whether or not a window ever connects ([startup-and-lifecycle.md](startup-and-lifecycle.md)).
An absent vsix makes it return at once. The operator installs nothing either way.

**The extension is installed once per pod, and an environment restart is how it is reinstated.**
One install serves the whole home: `--install-extension` unpacks into that shared `extensions/`
directory, which every server under the home reads — including one a later VS Code
update brings down, whose own `code-server` resolves the same directory with no `--extensions-dir`
of its own. So there is nothing for a second install to do, and the installer keeps **no state at
all** across pods: no stamp file, no vsix digest, nothing to consult. The alternative was a standing
per-tick check that the extension is still in the extensions dir, healing an operator's uninstall
within 30s. It was rejected: `.vscode-server` sits on the per-env persistent overlay
([home-and-overlays.md](../../controller/docs/kubernetes/home-and-overlays.md)), so anything the
installer wrote to remember its work would survive a restart and make restart-to-recover impossible —
and a restart is an acceptable price for the rarer fault. An extension that leaves the extensions
dir therefore comes back when the environment is next restarted, not on its own.

The attempt is spent **once, success or not**: a failed install is logged and not retried inside the
pod. The Remote root is searched first, so an editor release is the target only where the home holds
no installable Remote server; a server from either root installs into the same extensions folder, so
the order only picks which binary runs. Within a root, two rules decide which server the attempt is
spent on, and both read the tree's own directory name — what each `serverLayout` carries a `depth`
for.

- **A staging tree is never the target.** `<name>.staging` (CLIs before 1.137) and
  `<name>.staging-<uuid>` (1.137 on) mark a server tree the VS Code CLI is still unpacking, so it is
  a download in flight; under one attempt per pod it must not be the tree that attempt goes to.
  `stagedTree` is the one test for both forms, shared with the pod-start store prune that deletes the
  abandoned ones ([vscode-server-stores.md](vscode-server-stores.md)). Nothing here says such a tree
  could not install — a home tier holding nothing but staging trees simply means the installer keeps
  waiting for a real one.
- **The newest tree wins, where the CLI says which that is.** Each root's `lru.json` —
  `cli/servers/lru.json` under the Remote root, `lru.json` at the top of `serve-web/` — is the CLI's
  own recency index, a JSON array of tree names most-recent-first, and the first of its names present
  among that root's globbed trees is the one installed through. It is an undocumented CLI internal that can
  change shape without notice, so it is a **preference and never a gate**: absent, unreadable,
  unparseable, or naming none of the trees on disk, the pod still spends its attempt, on glob order.
  The legacy `bin/<commit>/` layout carries no such file and never did.

## What it runs of the worker's

Restoring a session panel runs the worker's non-interactive `kc session attach <name>` mode
([sessions/attach.md](sessions/attach.md)): that path reopens **panels** and recreates no session —
the worker's restore-all does that. The extension's palette entries run `kc` too, at
`kc session` and `kc project` ([sessions/connect-cli.md](sessions/connect-cli.md),
[project.md](project.md)), which is what keeps *that* half a delivery relationship: the worker owns
the verbs, the extension owns where they are offered.

The traffic is not one-way, though. The extension also reports which session panels its window is
showing, and the worker's
[phantom-attach reaper](sessions/phantom-attach-reaper.md) acts on that report and on its absence —
a dependency on the installed extension that packaging alone does not describe.

## Packaging the .vsix

`scripts/package-extension.sh`, run from `worker/`, packages the extension to the gitignored
`build/extension.vsix`. With no argument it packages the committed version and leaves `package.json`
clean; CI passes a build-numbered version, and the version-only flags apply on that branch alone.
The artifact is **built**, not collected: the subproject is TypeScript, and `vsce` compiles it
through the manifest's `vscode:prepublish` hook, so the script's own `npm ci` is what puts the
compiler in place ([vscode-extension/docs/compile.md](../../vscode-extension/docs/compile.md)).

The script is the single source CI invokes and **must** run before the **vsix** image build — that
image, not the worker's, `COPY`s the staged file in, and a build with no prior packaging run
hard-fails at that `COPY`. CI additionally asserts the staged file is non-empty. A dev `go build` or
`go test` needs no vsix. Never commit the staged `.vsix`.
