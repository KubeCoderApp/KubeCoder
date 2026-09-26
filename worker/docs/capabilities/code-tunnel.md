# The code-tunnel capability

The worker runs the VS Code CLI `code tunnel` so the operator can attach a local VS Code to the env
pod (D042). `capability.CodeTunnel` (`internal/capability/codetunnel.go`) is the state machine.

Two gates, and they are different questions. **Enablement** is purely "does the input carry a
`codeTunnel` block": with none, the tunnel routes answer `409 capability-unavailable` and neither
tunnel setup step exists at all. **Auto-start** is that block's own `autoStart` flag, which decides
only whether the `start-tunnel` step is enabled; an inactive tunnel can always be started later over
the API ([../setup/state-machine.md](../setup/state-machine.md)). Neither gate is a worker property:
the controller composes the block from `controllerConfig.codeTunnel` — deployment-wide, and the only
place a tunnel is configured, since no manifest and no profile can ask for one.

**A tunnel is what a deployment opts into, off unless it says otherwise (D219).** It is not free per
env: each one holds a slot of the capped, account-wide registration ledger the controller reaps
(D188), and every env references the same shared device login (D110), so a deployment that never
attaches this way still pays for it on every env it runs. The [sshd capability](sshd.md) opens the
same workspace over the same deep-link path (below), which leaves the tunnel one of two attach
routes rather than the way in.

Every status transition fires the `status-changed` poke from inside the setter that writes it — both
setters, the direct one and the identity-gated one the asynchronous stdout reader uses — so the
controller re-reads `/status` on each of them ([../api/notifications.md](../api/notifications.md)).

## Spawn, parse, state

`Start` is the single funnel (reached by both the autoStart setup step and the API). It links the
per-pod login onto the shared-home token (below), clears any stale tunnel lock the persistent data
dir carried across a restart (below), resolves the image-shipped extension vsix, spawns `code
tunnel`, and watches the merged stdout for ~4s for an immediate outcome. State is driven by parsing
the CLI's output lines:

- the v1.125.1 banner `➜ Tunnel: <name>` means **active** — the worker then builds its own deep-link
  URL (below) and never scrapes the web `vscode.dev` URL;
- a device URL + user code means **login_required** (surfaced for the operator to complete);
- process exit returns it to **inactive**.

`Start` and `Stop` are serialized behind a dedicated **op-lock** (distinct from the short field
guard). `Start` holds it across the running-check → spawn → record-process → mark-`starting` →
start-reader sequence and **releases it before** the passive ~4s poll, so two overlapping `Start`s
spawn `code tunnel` exactly once (the second sees the live process and short-circuits) and can never
orphan the first, while `Stop` takes the same op-lock (terminate, then kill after 5s; idempotent).
The asynchronous status reader is **identity-gated**: it writes the reported status only while its
process is still the current one, so a stale or crashed process's reader can never clobber a newer
process's status (both the EOF→inactive flip and the parsed active / login-required transitions are
gated).

## The deep-link URL (D088)

The reported `url` is a `vscode://vscode-remote/tunnel+<tunnel-name>/<path>?windowId=_blank` deep
link the worker builds from the tunnel name + a workspace rule — **not** the web URL. The path is
rooted at the *relative* form of the working dir (`work/<project>`); when exactly one
`*.code-workspace` file sits in the project root the path points at that file, otherwise (zero or
two-plus) at the folder. That path rule is shared code: the
[sshd capability](sshd.md)'s `ssh-remote+ubuntu@<host>` deep link carries the identical path, so the
two transports open the same thing. The `?windowId=_blank` query parameter opens the project in a **new** local
window; without it VS Code obeys the operator's own `window.openFoldersInNewWindow` setting. The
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

Only the login is shared across envs. `code_tunnel.json` (the tunnel identity) and `agent-host-token`
**persist per-env**: `.vscode-cli-data` is a per-env durable overlay, so the identity survives a pod
restart — a restart reuses the same tunnel id, and two concurrently-running envs still keep
**distinct** ids because their home subtrees are distinct. On `Start` the worker deletes the
stale tunnel **lock** (below); the host-token is **left in place** — it persists with the folder and
the worker does no special host-token handling on Start.

## Server retention (D088)

The `retain-vscode-server` setup step (`RetainServer`) redirects the per-pod CLI data dir's
version-keyed `servers` subdir onto a dedicated persistent dir (`~/.vscode-cli-servers`) via a
symlink, so the multi-hundred-MB VS Code Remote server **survives pod restarts**. That dir joins
onto the home path but is **not** shared across envs — the controller mounts it as a per-env
persistent overlay, so each env keeps its own server tree and one env's servers are never another's
blast radius. Only the version-keyed `servers` tree moves there; the mutable per-tunnel state stays
on the per-pod overlay. The step is idempotent and deletes nothing: what the store keeps from one
pod to the next — the servers the tunnel last ran — is the pod-start prune's rule
([../vscode-server-stores.md](../vscode-server-stores.md)), which runs before this step. It
always runs when the tunnel capability is present, before the tunnel starts (see
[../setup/state-machine.md](../setup/state-machine.md)), because an API-triggered start later must
still find the redirect in place.

## Extension install gating

`Start` resolves the image-shipped session-restore vsix relative to the worker executable (the
sibling `../share/extension.vsix`; see [../vscode-extension.md](../vscode-extension.md)) and appends
`--install-extension <path>` to the `code tunnel` argv **only when that read-only file exists** —
never on a compile-time presence check — so the flag can't point at a missing file. There is no
runtime write; a dev build with no vsix omits the flag (a loud `slog.Warn`).

This flag is the tunnel's half only. A Remote-SSH client downloads a **server tree** of its own
under `~/.vscode-server`, which this argv never brings up, so the worker waits for one to appear and
installs through it once per pod instead ([../vscode-extension.md](../vscode-extension.md)). The
installed extension itself lands in the one per-home `~/.vscode-server/extensions/` either way.

## Stale tunnel lock cleared on Start (B2)

`.vscode-cli-data` is a per-env durable overlay, so the CLI's tunnel **lock** — written beside
`code_tunnel.json` as `tunnel-<quality>.lock` (`<quality>` is `stable` for the channel the image
fetches) — survives a pod restart. That lock references a socket in `/tmp` (an ephemeral `emptyDir`),
so a persisted lock is **stale by construction** on restart: the same state a crash leaves on any
normal machine, which `code tunnel` already tolerates. `Start` deletes it **before** spawning `code
tunnel`, by glob `tunnel-*.lock` in the data dir — robust across the `<quality>` token the CLI
channel/version drifts across. The glob cannot match `code_tunnel.json`, the host-token, or the
sibling `forwarding-*` / `agent-host-*` locks (distinct prefixes), so the tunnel identity and
host-token are left untouched. A missing lock (fresh env / first start) is a no-op.

The worker never unregisters the tunnel on shutdown; `Stop` terminates the process and nothing more.
A periodic controller reaper owns all reclaim of the durable dev-tunnel registration slot.
