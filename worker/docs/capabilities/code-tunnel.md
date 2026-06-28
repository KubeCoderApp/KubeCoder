# The code-tunnel capability

The worker runs the VS Code CLI `code tunnel` so the operator can attach a local VS Code to the env
pod (D042). `capability.CodeTunnel` (`internal/capability/codetunnel.go`) is the state machine; the
tunnel is **always enabled and auto-started by default** (D057), matching the "one box, many shells"
model, though autoStart is a manifest flag and an inactive tunnel can be started later via the API.

## Spawn, parse, state

`Start` is the single funnel (reached by both the autoStart setup step and the API). It seeds auth,
resolves the image-shipped extension vsix, spawns `code tunnel`, and watches the merged stdout for
~4s for an immediate outcome. State is driven by parsing the CLI's output lines:

- the v1.125.1 banner `➜ Tunnel: <name>` means **active** — the worker then builds its own deep-link
  URL (below) and never scrapes the web `vscode.dev` URL;
- a device URL + user code means **login_required** (surfaced for the operator to complete);
- process exit returns it to **inactive**.

`Start` is re-entrant-safe (a live tunnel short-circuits) and `Stop` is idempotent (terminate, then
kill after 5s).

## The deep-link URL (D088)

The reported `url` is a `vscode://vscode-remote/tunnel+<tunnel-name>/<path>` deep link the worker
builds from the tunnel name + a workspace rule — **not** the web URL. The path is rooted at the
*relative* form of the working dir (`work/<project>`); when exactly one `*.code-workspace` file sits in
the project root the path points at that file, otherwise (zero or two-plus) at the folder. The
operator-facing https redirect that fronts this deep link is controller/bot-scoped (D089); the worker
only emits the `vscode://` link.

## Shared auth, per-env tunnel id (D088)

Auth is a single shared device login. At start the worker seeds **only** the account credential
(`token.json`) from a shared dir in the env's ZFS home into the per-pod CLI data dir, and on reaching
active writes it back — so a freshly created env skips device login and other envs reuse the login. It
**never** seeds or writes back `code_tunnel.json` or the tunnel lock, so each env keeps (or freshly
creates) its own tunnel id and two concurrently-running envs get **distinct** ids.

## Server retention (D088)

The `retain-vscode-server` setup step (`RetainServer`) redirects the per-pod CLI data dir's
version-keyed `servers` subdir onto a dedicated persistent shared-home dir via a symlink, so the
multi-hundred-MB VS Code Remote server **survives pod restarts**. Only the read-mostly, version-keyed
`servers` tree moves to the shared home (safe to share read-mostly across envs); the mutable per-tunnel
state stays on the per-pod overlay. It is idempotent and never wipes an existing persisted server. It
always runs when the tunnel capability is present, before the tunnel starts (see
[../setup/state-machine.md](../setup/state-machine.md)), because an API-triggered start later must
still find the redirect in place.

## Extension install gating

`Start` resolves the image-shipped session-restore vsix relative to the worker executable (the
sibling `../share/extension.vsix`; see [../vscode-extension.md](../vscode-extension.md)) and appends
`--install-extension <path>` to the `code tunnel` argv **only when that read-only file exists** —
never on a compile-time presence check — so the flag can't point at a missing file. There is no
runtime write; a dev build with no vsix omits the flag (a loud `slog.Warn`). `fsutil.CopyFile` (used
for the auth seed/writeback) copies contents + the exec bit but no directory metadata, since the
shared-store root is foreign-owned.
