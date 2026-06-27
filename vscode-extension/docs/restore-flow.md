# The restore flow

How the extension goes from "VS Code started" to "one freshly-attached panel per live
session." The decision logic is the pure `planRestore` (`lib/plan.js`); the host glue is
`extension.js`.

## Activation

The extension activates on `onStartupFinished` (`package.json`). On activate it creates the
`KubeCoder Session Restore` output channel (pushed to `context.subscriptions` so the host
disposes it), registers the on-demand `kubecoder.restoreSessions` command, and runs the
restore once. **Activation never throws** — both the activation run and the command are wrapped
so a thrown/rejected error is caught and logged, never surfaced as a failed activation (EX-08).

## Idempotency — two guards

VS Code does not enforce unique terminal names, so a double-open must be prevented in code.
Two guards do it:

- **A module-level in-flight guard** serializes `runRestore`: if a run is in flight, a second
  invocation awaits it rather than starting an interleaving run. This covers the
  `onStartupFinished` re-fire on a window reload racing the manual command (REQ-18 / EX-06).
- **A per-create live re-read**: immediately before creating each panel, the loop re-checks the
  live `vscode.window.terminals` set and skips a name already open — a cheap complement that
  also catches a terminal the host opened between snapshot and create.

## The planRestore pipeline

`planRestore(sessions, workspaceFolders, openTerminalNames)` is a pure transform from plain
data to an ordered list of panel descriptors:

1. **Running + well-formed filter.** Keep only sessions with `state === "running"` and a
   non-empty `name` + `cwd`; malformed entries are dropped one by one, never fatal.
2. **Workspace-folder scoping.** With no folders open, every running session is kept
   (no-folders-opens-all, REQ-07). Otherwise a session is kept only if some folder *owns* its
   cwd, where a folder `F` owns `cwd` when `cwd === F` or `cwd` is under `F` — the boundary
   compare uses `F + "/"` so `/work/a` does not own `/work/ab`. The comparison is **verbatim**,
   no normalisation or `realpath` (the D082/D087 verbatim-compare discipline). The
   **longest-owning** folder wins, so a session under nested folders opens exactly once.
3. **Numeric-aware ordering.** Sort by name with numeric collation, so `claude` < `claude-2` <
   `claude-10` (not the lexicographic order that would put `claude-10` first).
4. **Dedupe seeded from open terminals.** Seed the seen-set from `openTerminalNames` and skip
   any session whose name is already seen — folding already-open dedupe and within-list dedupe
   into one pass.
5. **Map to descriptors.** Each becomes `{ name, cwd, command, takeFocus }`; only index 0 takes
   focus.

## Transient terminals and the attach command

Each panel is created **transient** — `isTransient: true` in `buildTerminalOptions`
(`lib/terminal.js`, slice 037). This opts the terminal out of VS Code's own terminal
persistence, so VS Code does not revive it as a dead shell across a window reload. That makes
the extension the **sole opener** of session panels: it reopens exactly the currently-live
sessions, freshly attached, by construction (EX-09).

The command sent into each panel is **`exec worker session attach <name>`**, not a bare `worker session attach
<name>`. It is `sendText`'d into the panel's login shell, so the shell runs its init (resolving
PATH/env) and then `exec` **replaces** the shell process with attach; when attach exits there
is no shell prompt to fall back to, so VS Code disposes the panel rather than leaving a dead
shell. The worker side of `worker session attach` is documented in the worker's session docs.

Focus follows the descriptor: `show(false)` focuses index 0, `show(true)` reveals the rest
without stealing focus (EX-05).
