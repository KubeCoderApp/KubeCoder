# Launching & resuming Claude

How the worker configures Claude for fully unattended launch and resumes a session across a pod
restart. The policy render (`RenderPolicy`, `internal/setup/claude.go`) writes the managed policy
before the dev container starts, the `render-claude-md` step (`InstallClaude`, the same file) writes
the home-side config, and the launcher (`internal/setup/launch.go`) starts Claude in tmux.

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

## The managed policy renders before the dev container starts

The managed policy is the set of files in `Config.ManagedClaudeMdDir`, the container-local
`/etc/claude-code`: the per-env preamble ([claude-md-template.md](claude-md-template.md)), the two
generated hook scripts `record_session.sh` and `signal_activity.sh` at 0755, the managed settings
that register them and, in a granted environment, the fleet registration — the last two below. The
scripts share one discipline, stated once at the end of the SessionStart section.

`RenderPolicy` writes all of them, and nothing else writes there. The binary's `renderpolicy` mode
([../binary-modes.md](../binary-modes.md)) runs it once per pod start as the `policy-render` init
container's command, before the dev container exists, and the dev container mounts the directory
read-only, so a session cannot rewrite the policy it runs under
([home-and-overlays.md](../../../controller/docs/kubernetes/home-and-overlays.md), D137). The render
works from `env.json` and the pod variables `KUBECODER_MANUAL_URL` and `KUBECODER_MCP_URL`, and
writes each file whole over whatever an earlier render left: the emptyDir keeps its contents when
the pod's sandbox is recreated and the init container runs again.

The mode exits 0 whatever the render did — a failing init container is restarted and holds the pod
in its init phase, where no worker serves the `/readyz` a failure belongs on — and records the
outcome beside the policy instead, as `render-outcome.json`: `{"rendered": true}`, or `false` with
the render's `error`. It first deletes the outcome an earlier run left, so a run that can record
nothing leaves none behind. The daemon's `render-claude-md` step (`InstallClaude`) reads it last,
after its home-side writes — the best-effort `SeedLauncherConfig` above and `writeClaudeSettings`
below: a recorded failure fails the step with the render's own error, and a missing or unreadable
outcome fails it too ([state-machine.md](state-machine.md)). The step writes nothing under
`/etc/claude-code`.

## The hooks register in managed settings, not the shared home (D235)

The **three** hook-event registrations — the `SessionStart` reporter and the two turn-boundary events
below, each a single matcher-less group built by one `hookRegistration` helper — are written by
`writeManagedSettings` into `managed-settings.json` in `Config.ManagedClaudeMdDir`, Claude Code's
Linux managed-settings scope and the same container-local `/etc/claude-code` the per-env preamble
renders into (D137, [claude-md-template.md](claude-md-template.md)). The render is that
directory's only writer, so the file is written **whole** — through the shared unlocked atomic-write
primitive at 0644, with no read and nothing to merge.

`writeFleetMCPConfig` writes another file there on the same terms, `fleet-mcp.json`, and only in an
environment the controller granted the `fleetAdmin` capability: the MCP registration that puts
KubeCoder's north adapter in front of this pod's Claude, under the server key `kubecoder-fleet`. Its
endpoint comes from the pod variable the controller projects and its bearer stays a `${VAR}`
reference the file never resolves, so the token is never written to disk. Its remaining key is a
per-server call `timeout` (`fleetmcp.CallTimeoutMs`, 65 minutes expressed in milliseconds), which is
what makes a fleet tool's own wait usable at all: it is Claude Code's hard per-call timer, and it
lifts the idle watchdog (300 s by default for an http server), which counts only responses and
progress notifications — never the north adapter's keepalive pings — so without it a wait past five
minutes dies client-side. `internal/fleetmcp` owns the path, the two variable
names, the timeout and the content; nothing else in the worker spells them
([../../../docs/platform/fleet-admin.md](../../../docs/platform/fleet-admin.md)).

Managed scope is what keeps a worker-owned registration out of `~/.claude/settings.json`, which is
fleet-shared and the operator's ([../../../docs/platform/shared-home.md](../../../docs/platform/shared-home.md)).
Nothing is lost by the move: `hooks` is a list-type settings key, so entries from every scope merge
**additively** rather than the highest scope winning, and the worker's three add to whatever the
operator registered rather than displacing it. Verified on Claude Code 2.1.250 — a managed hook and
a user hook on one event both fire, neither blocking the other.

`writeClaudeSettings` owns `~/.claude/settings.json`, for the skip-dangerous-permissions flag alone,
merged into whatever is already there. It also **prunes** the worker's own hook registrations from
that file: the shared home outlives the pod and carries what earlier workers wrote there, and leaving
those in place would double-fire every hook beside the managed copy. The prune matches on `command`
against the script paths those workers registered, under `~/.claude/kubecoder/`, and drops one
**entry** at a time — a group that empties goes, then the event key, then the `hooks` map — so an
operator hook that shares an event
with a worker one survives it. The write shares the same **unlocked** atomic-write primitive (temp +
fsync + rename, at 0644) and is deliberately **not** lock-gated: Claude Code holds no lock on
`settings.json` (D138 scope), so it keeps a permissive read and regenerates on a parse error.

## The SessionStart hook (D041)

The hook script (`hookScript`, reproduced byte-for-byte) **POSTs a started-session report** — the
session name (`$KUBECODER_SESSION_NAME`, the name the worker injects at launch), the session id, cwd
and a timestamp — to the worker's **localhost report endpoint** on every startup/resume. There
are no marker files: the worker is the **sole writer** of the registry, and it folds the report's
authoritative id + cwd + last-activity into the registry regardless of report arrival order (see
[../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md) and
[../api/localhost-subpath.md](../api/localhost-subpath.md)). This is what makes a session resumable
after a pod restart.

**Both hooks no-op when `$KUBECODER_SESSION_NAME` is unset or empty** — each exits 0 before reading
stdin. Managed settings are container-wide, so every `claude` in the dev container runs the hooks —
including one the worker never launched (an operator's own terminal session), which has no session
name and so nothing to report or signal; without the guard `set -u` would kill the script and Claude
would print a `SessionStart:startup hook error`. The same guard is what keeps the turn-boundary hooks
inert inside a **headless** session: the worker injects the session name into the tmux launch line
alone, so a headless `claude` runs them without it.

**A `claude` started by hand *inside* a session reports under that session's name.** The launch
command `export`s `$KUBECODER_SESSION_NAME` before it `exec`s Claude, so every descendant of that
session — the shell behind a Bash tool call included — inherits it, and the hook a hand-started
nested `claude` fires is indistinguishable from the real one's. Its report carries the nested
conversation's own id and cwd under the outer session's name, and the fold overwrites the row with
them, so a pod restart resumes the wrong conversation. Start such a `claude` as
`env -u KUBECODER_SESSION_NAME claude …` and the hook no-ops on the guard above, leaving the registry
alone. A row already taken over is corrected by the next report under that name — the outer session's
own hook firing again on a resume after a restart.

Each POST is **best-effort with a bounded ~5s retry** (a few attempts + a short sleep) so a
not-yet-bound listener or a transient blip is absorbed; on exhaustion the hook logs to stderr and
exits 0, so no hook materially blocks Claude. Both post over loopback `curl`,
not a `worker` CLI subcommand — so `curl` in the dev image is a requirement of this path. Each script
is pinned byte-for-byte by its own golden ([../testing.md](../testing.md)).

## The turn-boundary hooks

`signal_activity.sh` (`activityHookScript`) POSTs an **empty body** to
[`POST /local/sessions/activity`](../api/localhost-subpath.md#turn-boundary-poke), which folds the
two values a turn moves — the transcript-derived `title` and `lastActivityAt` — onto the registry and
sees the controller poked to re-read `/status`. The hook itself carries nothing and computes
nothing: it only has to say that a boundary happened, and the worker reads the transcript Claude has
just appended to. It never reads stdin either.

It is registered on **`UserPromptSubmit` and `Stop`** — the prompt landing in the transcript, and the
answer being complete — the two events that bracket one turn. The per-tool events (`PreToolUse` /
`PostToolUse`) are deliberately **not** registered here: they fire many times inside a single turn
and would poke per tool call. The one `PreToolUse` hook the worker does register — a sandboxed
headless turn's write-scope check — rides that turn's own `--settings` value, never managed settings
([../sessions/headless-engine.md](../sessions/headless-engine.md#a-boxed-session)).

## The launch + survival dance (D049)

`BuildClaudeCommand` builds the tmux command: it exports `$KUBECODER_SESSION_NAME`, `cd`s to the
resolved absolute cwd (verbatim — already resolved, see [../cwd-resolution.md](../cwd-resolution.md)),
and `exec`s `claude` — with `--resume <id>` when an id is given, fresh otherwise. In a `fleetAdmin`
environment the line **leads** with `--mcp-config <the registration>`, ahead of both `--resume` and
`--dangerously-skip-permissions`: the flag is variadic, so any following argv entry that is not
itself a flag is swallowed as a second config — which is exactly what the positional below would be.
Only flags may follow it. Either form may get
one more token, the **positional prompt** Claude submits as that session's next turn: on a resume the
boot restore selected a nudge for, that nudge's wording
([../sessions/restore-nudge.md](../sessions/restore-nudge.md)); on a fresh launch, the create's own
first instruction ([../sessions/first-instruction.md](../sessions/first-instruction.md)). The two
sources are the branch's two arms, so an argv carries one of them or neither.

It also **configures the session's tmux to pass Claude's terminal title through** (WK-02): the argv
chains two `;`-delimited tmux commands after the inner `bash -lc` command — `set-option -g set-titles
on` and `set-option -g set-titles-string '#T'` — so the outer attached terminal's title tracks Claude
Code's `#T` pane title (the task it sets via an OSC escape). Both options are **global (`-g`)** so they
hold regardless of any operator `~/.tmux.conf`. Each `;` is a standalone argv element (tmux's command
separator) and `wexec` runs tmux directly (no shell), so the `;` and `#T` pass through literally.

A third link registers a global **`client-attached` hook**. It sets the attached session's
`set-titles-string` to `Claude Code`, then unsets it a second later (`run-shell -b -d 1 -C`), so
every client is shown that title first and the pane's real title straight after. VS Code needs that
first title. Under its default `terminal.integrated.tabs.title` of `${process}`, a tab shows the
process name (`tmux`) and ignores OSC titles until one matches `/claude\s*code/i`. That match marks
the terminal as an agent CLI, and from then on its tab follows every OSC title. A fresh Claude
sends `✳ Claude Code` itself. A resumed one sends only its session name, so without the hook its
tab would show `tmux` for good.

`tmux new-session -d` returns success the instant the detached session is created, so its exit code
says nothing about whether Claude survived. The launcher therefore **polls** liveness across a 3s
settle window, bailing the moment the session dies — and its two callers take that poll differently:

- **The boot restore** drives `LaunchSession`, which **blocks** on the poll. Resume by
  recorded id is the only robust unattended resume — a bare `--continue` would need a TTY or guess —
  so a non-surviving `--resume` falls back to a **fresh** launch keeping the slot (D049). Only a
  genuinely failing fresh launch raises (failing setup → `/readyz` not ready, the correct loud
  failure).
- **Create** takes the same work split in two — `SpawnSession` (everything up to and including the
  `tmux new-session -d`) and `AwaitSurvival` (the poll alone, run off the request path) — see the
  optimistic create path below.

Both halves share `prepareLaunchDir`, so a missing launch dir degrades to a fallback on either path
(D091, see [../cwd-resolution.md](../cwd-resolution.md)).

## The optimistic create path (D157)

On **create** the worker persists the registry row, emits the open-session signal, and **returns as
soon as tmux has spawned Claude** (`Manager.Start` → `spawnAndRecord` → `SpawnSession`); survival is
decided afterwards on a background watch (`watchLaunch` → `AwaitSurvival`). That deliberately breaks,
**for the create path only**, two invariants the blocking era held: "persist ONLY after survival" and
"the emit is strictly after launch success". The poll was ~3s of a ~4s create, and the operator took
the latency over the guarantee.

What still holds: the failures that strike **before the row exists** — a failing tmux **spawn** or a
failing registry write — still error with **no row and no emit** (a 500 on surface ③), and **the
boot restore keeps the blocking poll** and D049's resume→fresh fallback — only create is
optimistic.

The accepted consequence: a fresh Claude that dies instantly now yields a **successful** create whose
session then disappears from the list once reaped, instead of a 500. The **reap**, not the poll, is
the arbiter of a death — a deliberate teardown inside the settle window (a `Stop`, whose row is
already gone; a SIGTERM flip, which is was-running) is
indistinguishable from a death to the poll, so it reaps nothing and logs nothing. A real launch death
is reaped and logged by whichever reaper gets there first: the watch (its `slog.Error` *session died
right after launch* plus the reap's `slog.Info`) or, when the 3s monitor tick wins the race, the
monitor (the reap's `slog.Info` alone). The dead row always goes; the ERROR line is the watch's.

Because the row is persisted before the `SessionStart` hook has reported, a create's `sessionId` is
**typically empty**, converging to the real id when the report folds (see
[../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md)).

The open-session signal's one consumer — the **VS Code extension** — needs no change for any of this:
its panel *is* a `kc session attach <name>` process (no shell), so when attach exits with the dying
tmux session there is nothing to fall back to and VS Code disposes the pane with its exit alert (the
extension's [restore flow](../../../vscode-extension/docs/restore-flow.md)). Nothing lingers, nothing
is suppressed.
