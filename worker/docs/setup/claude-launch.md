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
`SeedProjectTrust` does the same trust-flag merge for a chosen launch cwd at launch time.

Both `~/.claude.json` sites route through **one reusable locked-atomic merge helper**
(`mergeClaudeConfig`) that interoperates with Claude Code's own directory lock on the shared home and
is **best-effort** — a lock-contention, corrupt-file, or write failure is logged and skipped, never
gating `/readyz` and never failing a launch, because the merge is idempotent and self-heals on the next
start/launch (D138). The full contract — the literal-path lock, 10 s staleness by lock-dir mtime,
worker-retries/Claude-doesn't, the atomic 0600 write-through-symlink, and the failure arms — is in
[claude-json-write-discipline.md](claude-json-write-discipline.md).

`writeClaudeSettings` writes `~/.claude/settings.json` with the `SessionStart` hook and the
skip-dangerous-permissions flag. It shares the same **unlocked** atomic-write primitive (temp + fsync +
rename, at 0644) but is deliberately **not** lock-gated: Claude Code holds no lock on `settings.json`
(D138 scope), so it keeps a permissive read and regenerates on a parse error.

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

It also **configures the session's tmux to pass Claude's terminal title through** (WK-02): the argv
chains two `;`-delimited tmux commands after the inner `bash -lc` command — `set-option -g set-titles
on` and `set-option -g set-titles-string '#T'` — so the outer attached terminal's title tracks Claude
Code's `#T` pane title (the task it sets via an OSC escape). Both options are **global (`-g`)** so they
hold regardless of any operator `~/.tmux.conf`. Each `;` is a standalone argv element (tmux's command
separator) and `wexec` runs tmux directly (no shell), so the `;` and `#T` pass through literally.

`tmux new-session -d` returns success the instant the detached session is created, so its exit code
says nothing about whether Claude survived. `LaunchSession` therefore **polls** liveness across a 3s
settle window, bailing the moment the session dies. Resume by recorded id is the only robust
unattended resume — a bare `--continue` would need a TTY or guess — so a non-surviving `--resume`
falls back to a **fresh** launch keeping the slot (D049). Only a genuinely failing fresh launch raises
(failing setup → `/readyz` not ready, the correct loud failure). A missing launch dir degrades to a
fallback (D091, see [../cwd-resolution.md](../cwd-resolution.md)).
