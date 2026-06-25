# Launching & resuming Claude

How the worker configures Claude for fully unattended launch and resumes a session across a pod
restart. The render step (`RenderAndInstallClaude`, `internal/setup/claude.go`) writes the config; the
launcher (`internal/setup/launch.go`) starts it in tmux.

## Configuring for unattended launch

`SeedLauncherConfig` merges the unattended-launch flags into `~/.claude.json` — it is a per-start
**merge, never an overwrite**, preserving the operator's MCP config and every other key (the shared
home means an overwrite would clobber, D061). It sets the onboarding/theme/startup flags, seeds the
per-project **trust flags** for the launch cwd so a session never stalls at the folder-trust dialog,
and registers the loopback MCP server (see [../api/mcp-server.md](../api/mcp-server.md)).
`writeClaudeSettings` writes `~/.claude/settings.json` with the `SessionStart` hook and the
skip-dangerous-permissions flag.

## The SessionStart hook (D041)

The hook script (`hookScript`, reproduced byte-for-byte) records, on every startup/resume, the
current session id to a **per-session-name marker** keyed by `$KUBECODER_SESSION_NAME` — the name the
worker injects at launch. The worker is the **sole writer** of the registry; the hook only ever writes
a marker, which the worker folds into the registry (see
[../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md)). This is what makes a session
resumable after a pod restart.

## The launch + survival dance (D049)

`BuildClaudeCommand` builds the tmux command: it exports `$KUBECODER_SESSION_NAME`, `cd`s to the
resolved absolute cwd (verbatim — already resolved, see [../cwd-resolution.md](../cwd-resolution.md)),
and `exec`s `claude` — with `--resume <id>` when an id is given, fresh otherwise.

`tmux new-session -d` returns success the instant the detached session is created, so its exit code
says nothing about whether Claude survived. `LaunchSession` therefore **polls** liveness across a 3s
settle window, bailing the moment the session dies. Resume by recorded id is the only robust
unattended resume — a bare `--continue` would need a TTY or guess — so a non-surviving `--resume`
falls back to a **fresh** launch keeping the slot (D049). Only a genuinely failing fresh launch raises
(failing setup → `/readyz` not ready, the correct loud failure). A missing launch dir degrades to a
fallback (D091, see [../cwd-resolution.md](../cwd-resolution.md)).
