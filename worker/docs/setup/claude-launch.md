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

The hook script (`hookScript`, reproduced byte-for-byte) **POSTs a started-session report** — the
session name (`$KUBECODER_SESSION_NAME`, the name the worker injects at launch), the session id, cwd,
source, and resumedFrom — to the worker's **localhost report endpoint** on every startup/resume. There
are no marker files: the worker is the **sole writer** of the registry, and it folds the report's
authoritative id + cwd + last-activity into the registry (and holds resumedFrom in memory for
`/status`) regardless of report arrival order (see
[../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md) and
[../api/localhost-subpath.md](../api/localhost-subpath.md)). This is what makes a session resumable
after a pod restart.

The POST is **best-effort with a bounded ~5s retry** (a few attempts + a short sleep) so a
not-yet-bound listener or a transient blip is absorbed; on exhaustion the hook logs to stderr and
exits 0, so Claude's `SessionStart` is never materially blocked. The hook posts over loopback `curl`
(the dev image ships `curl` + `jq`), not a `worker` CLI subcommand.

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

## tmux title passthrough (WK-02/#99)

`BuildClaudeCommand` chains two extra tmux commands onto the SAME `new-session` invocation, appended
after `titlePassthroughArgs(name)` as standalone `;`-separated argv tokens (tmux's own multi-command
separator — the launch runs with `wexec.Spec.Shell` false, so the literal `;` reaches tmux directly,
exactly like `tmux cmd1 \; cmd2` typed at a shell, with no shell involved here to need the backslash):

```
tmux new-session -d -s <name> bash -lc <inner> \
  ; set-option -t <name> set-titles on \
  ; set-option -t <name> set-titles-string "#T"
```

`set-titles on` alone is **not** sufficient: it makes tmux set the outer terminal's title from
`set-titles-string`, whose default is tmux's own `#S:#I:#W` (session:window) format — not the running
program's title. Pointing `set-titles-string` at `#T` (the pane-title format token, populated from the
OSC/`ESC]2;` title-setting escape Claude Code emits) is what makes the attached terminal show Claude's
own title. Both options are set **per-session**, targeted by the **plain exact session name** — NOT
`session.TmuxTarget`'s `=<name>` exact-match form used elsewhere (see
[../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md)) and never `-g`/global: real
tmux's `set-option -t` **rejects** the `=` exact-match prefix (`no such session: =<name>`, exit 1) —
that prefix is honoured only by the session-lookup commands (has-session/kill-session/attach), never
by `set-option` — and because these commands are chained onto the same invocation, that rejection
failed the whole `new-session` invocation, 500ing every session launch (a hotfixed, live-verified
prod regression on tmux 3.5a). The plain name is still safe against tmux's prefix-matching (#39):
the session was just created by the preceding `new-session -s <name>`, so an exact-name match
resolves to it and cannot cross to a same-prefix sibling like `claude-2` — no `=` prefix is needed
(or accepted) to get that exactness here. A session-scoped set still overrides whatever an operator's
`~/.tmux.conf` set as the server-wide default at tmux-server start (precedence, not file-load order).
tmux's own sequential command execution within one invocation guarantees `set-option` never runs
before `new-session` creates the session — no Go-level synchronization is involved. Because the tail
is appended, `BuildClaudeCommand`'s inner `bash -lc` command sits at the FIXED argv index 7, not the
trailing element.

The on-screen result (the attached terminal actually showing Claude's title) is LV-01 — a real tmux +
a real terminal validated live, not sandbox-testable; the test suite only asserts the emitted argv
shape.
