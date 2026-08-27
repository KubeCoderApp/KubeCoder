# Shipping and installing the VS Code extension

The worker ships KubeCoder's VS Code extension and installs it into every VS Code server an operator
can attach to the pod, so that window can see the environment and reach its verbs (D095) — most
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

## Two servers, two install paths

There are two VS Code servers an operator can end up attached to, and only one of them has an
install hook.

**Over the tunnel**, the CLI owns the server, so the tunnel start path appends
`--install-extension <path>` to the `code tunnel` argv **only when the vsix is present** — absent
omits the flag entirely with a loud warning, so the flag and the file can never diverge
([capabilities/code-tunnel.md](capabilities/code-tunnel.md)).

**Over Remote-SSH**, the *client* downloads its own server into `~/.vscode-server` and there is no
such hook — `remote.SSH.defaultExtensions` takes marketplace ids only. The two paths install into
**disjoint server trees**: the tunnel's servers live under the per-pod CLI data dir (redirected to
`~/.vscode-cli-servers`), so the globs below can never select one. What is *not* disjoint is where
an installed extension ends up — `~/.vscode-server/extensions/` is one shared per-home directory
every server under that home reads, so a tunnel window's copy and a Remote-SSH window's copy are the
same files. So `vscodeext.Installer` polls instead: every 30s it globs both Remote server layouts
(`cli/servers/*/server/bin/code-server` and the legacy `bin/*/bin/code-server`) under
`~/.vscode-server` and runs each server's own `code-server --install-extension <vsix> --force`. It
makes one pass immediately, so a pod that comes back to a server the home tier kept does not wait
out an interval, and it runs off the readiness path — an env is Ready whether or not a window ever
connects ([startup-and-lifecycle.md](startup-and-lifecycle.md)). An absent vsix makes it return at
once.

**What "already installed" means here is the vsix's own sha256**, recorded in a
`.kubecoder-extension` stamp inside each server's directory. The worker cannot read the version
inside the package — the resolver yields a path and a presence bool, and the version is baked in at
package time — so the file's content stands in for it. No stamp ⇒ install; a deploy shipping a
different vsix ⇒ digest mismatch ⇒ reinstall with `--force`; every other pass is one file read. The
stamp rides the tree it describes, so a removed server forgets by itself, and a failed install
writes none, so the next pass retries it — which is also what covers a server whose tree is still
being unpacked. The stamp is **derived state, not a fact about the extensions dir**: it records
that this worker installed this vsix for this server, and it says nothing about whether the shared
extensions dir still holds the result.

The operator installs nothing either way. Over SSH the install lands within 30s of the server
appearing, which is mid-connect, so the first window onto a brand-new server is the one that may
need a reload before the panels are there.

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
