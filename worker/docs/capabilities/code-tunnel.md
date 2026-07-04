# The code-tunnel capability

The worker runs the VS Code CLI `code tunnel` so the operator can attach a local VS Code to the env
pod (D042). `capability.CodeTunnel` (`internal/capability/codetunnel.go`) is the state machine; the
tunnel is **always enabled and auto-started by default** (D057), matching the "one box, many shells"
model, though autoStart is a manifest flag and an inactive tunnel can be started later via the API.

## Spawn, parse, state

`Start` is the single funnel (reached by both the autoStart setup step and the API). It links the
per-pod login onto the shared-home token (below), resolves the image-shipped extension vsix, spawns
`code tunnel`, and watches the merged stdout for ~4s for an immediate outcome. State is driven by
parsing the CLI's output lines:

- the v1.125.1 banner `➜ Tunnel: <name>` means **active** — the worker then builds its own deep-link
  URL (below) and never scrapes the web `vscode.dev` URL;
- a device URL + user code means **login_required** (surfaced for the operator to complete);
- process exit returns it to **inactive**.

`Start` is re-entrant-safe (a live tunnel short-circuits) and `Stop` is idempotent (terminate, then
kill after 5s). On a clean worker shutdown the tunnel is also **unregistered** (see below).

## Concurrent-caller safety: the op lock + generation guard

`Start`'s re-entry guard and `Stop` are also safe against CONCURRENT callers — not just re-entry
from one goroutine — because the autoStart setup step and an API-triggered start/stop can overlap
in practice. A dedicated `opMu` (distinct from the field-guard mutex) serializes the whole
running-check → spawn → handle-store sequence in `Start` and the whole terminate → wait → kill
sequence in `Stop` end-to-end: whichever of two overlapping `Start` calls arrives second sees the
first's already-live process and returns without spawning (so an overlapping `Start` can never
double-spawn or orphan the first process), and a `Start` racing a `Stop` blocks until the `Stop`
fully completes (so a `Start` can never interleave mid-kill and resurrect a handle `Stop` is tearing
down). The ~4s settle poll after a successful spawn runs WITHOUT the op lock held, so it never
blocks a concurrent `Stop`.

Separately, the output-reader goroutine (`readOutput`) is generation-guarded: each successful spawn
bumps a `generation` counter, and the reader's terminal EOF-driven inactive-flip only fires when its
own generation is still current. A stale reader belonging to a crashed/previous process can
therefore never clobber a newer process's status once a quick restart has already spawned its
successor.

## The deep-link URL (D088)

The reported `url` is a `vscode://vscode-remote/tunnel+<tunnel-name>/<path>` deep link the worker
builds from the tunnel name + a workspace rule — **not** the web URL. The path is rooted at the
*relative* form of the working dir (`work/<project>`); when exactly one `*.code-workspace` file sits in
the project root the path points at that file, otherwise (zero or two-plus) at the folder. The
operator-facing https redirect that fronts this deep link is controller/bot-scoped (D089); the worker
only emits the `vscode://` link.

## Auth by reference, per-env tunnel id (D110, refines D088)

Auth is a single device login held **once** in the shared ZFS home and **referenced** by every env.
At start `linkSharedAuth` creates an **absolute** symlink `<data>/token.json → <shared>/token.json`
(mirroring `RetainServer`'s idempotent occupant-removal: a correct link is a no-op, any other occupant
— a stale regular file or a stale link — is removed and re-linked, and the shared target is never
touched). A token refresh by any env is therefore the login **every** env sees, and a shut-down/idle
env can never resurrect a stale copy — there is no copy-back step. On the **first-ever** login the
shared `token.json` does not exist yet, so the per-pod link is intentionally **dangling**; the CLI's
in-place device-login write lands **through** it into the shared home, so every later env starts
authenticated (WK-05).

Only the login is shared this way. `code_tunnel.json`, the tunnel lock, and `agent-host-token` stay
**per-pod**, so each env keeps (or freshly creates) its own tunnel id and two concurrently-running
envs get **distinct** ids (#65).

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
runtime write; a dev build with no vsix omits the flag (a loud `slog.Warn`).

## Unregister on clean shutdown (D123)

The dev tunnel is registered **durably** with the dev-tunnel service under the deterministic name
`kubecoder-<6hex>`, and that registration outlives the local `code tunnel` process — `Stop` only
terminates the process. So on a clean worker shutdown (the SIGTERM/SIGINT graceful teardown in
`serveLoop`) the worker runs `code tunnel unregister` to release the env's Microsoft per-user
registration slot, releasing it on both stop and delete. It runs via a private `exec.CommandContext`
seam (NOT the blocking `wexec.Runner`, so a 5s timeout actually bounds it), with no `--name` (the
subcommand acts on the data dir's `code_tunnel.json`) and the same tunnel env (`VSCODE_CLI_DATA_DIR` +
the keychain vars). It is gated on the tunnel being enabled and is **best-effort**: a non-zero exit or
a timeout is logged and swallowed. It is the **last** step of the teardown (after the running-session
flip and all three server shutdowns; see [../startup-and-lifecycle.md](../startup-and-lifecycle.md)),
so it can never block or fail the rest. A force-`Kill` (grace 0 → SIGKILL) cannot run it; that orphaned
slot is an accepted gap.
