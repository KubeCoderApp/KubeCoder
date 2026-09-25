# Delivering a message into an interactive session

`POST /sessions/{name}/inbox` writes one message into an interactive session's running Claude
through Claude Code's cross-session inbox — the contract is
[worker-api.md](../../../docs/api/worker-api.md#deliver-a-message-into-an-interactive-session). It
is generic: the text is the caller's, and the worker adds only the wrapper and its own sender name,
`kubecoder` (`session.InboxSender`). The controller is its one caller, for the headless-response
nudge ([fleet-admin.md](../../../docs/platform/fleet-admin.md), D277). The route is surface ③'s alone:
the localhost sub-path does not mount it, and neither `kc` nor the in-pod MCP tools reach it.

## The inbox is Claude Code's, and undocumented

Every running `claude` listens on a Unix socket, named by its pid, for messages from other sessions.
Claude Code documents neither the socket's path nor the line it accepts: both were read from the
2.1.282 bundle and proved live on that version. `internal/session/inbox.go` and
`config.DefaultClaudeInboxDir` are the only places in the worker that know any of it, so a Claude
Code change lands there and nowhere else. No automated guard catches such a change.

The line is one JSON object, newline-terminated: a user message as Claude Code's stream-json input
spells one, whose content is the cross-session wrapper.

```json
{"type":"user","message":{"role":"user","content":"<cross-session-message from-name=\"kubecoder\" from-mode=\"bypass\">\n<text>\n</cross-session-message>"}}
```

The text goes in verbatim, with HTML escaping off so `<` and `>` travel as themselves.
`from-mode="bypass"` is the mode `BuildClaudeCommand` launches every interactive session in
(`--dangerously-skip-permissions`). The connect and the write are each bounded at 2 s
(`inboxTimeout`); the socket answers nothing, so a delivery means the line was written.

## Which socket is the session's

The worker keeps no Claude pid. `TmuxPanePid` reads it on every delivery, as the pid of the process
in the session's first tmux pane — `tmux list-panes -s -t '=<name>:' -F '#{pane_pid}'`, first line.
The launch line `exec`s `claude` ([../setup/claude-launch.md](../setup/claude-launch.md)), so the
pane's pid is Claude's, and a relaunch of Claude in the session is followed without any bookkeeping.
Claude Code's own `~/.claude/sessions` registry is no substitute: it lives in the fleet's shared
home, so its pids collide across pods
([restore-nudge.md](restore-nudge.md#the-evidence-claude-codes-own-status-file)).

The target's trailing colon is load-bearing. `list-panes` reads `-t` as a window, and a bare
`=claude` that names no window resolves to another session's panes (tmux 3.5a); `=claude:` is the
session named exactly `claude` or nothing ([registry-and-tmux.md](registry-and-tmux.md#exact-match-tmux-targeting)).
The real-tmux test in `session/inbox_test.go` pins it.

The socket is `<Config.ClaudeInboxDir>/<pid>.sock`, the directory defaulted to `/tmp/cc-socks`
([../config-input.md](../config-input.md#path-seams-not-env-vars)). Where the socket is bound is
Claude Code's choice, not the worker's: a Claude bound anywhere else makes every delivery answer
`session-unavailable`.

## The answers

- **A headless name** is refused by the Drive coordinator with `ErrNotInteractive` before the
  manager is reached — interactive and headless names share one namespace
  ([headless-engine.md](headless-engine.md#the-single-cross-kind-name-authority-d149)). The route
  answers `409 conflict`.
- **A name the registry does not track** is `ErrUnknownSession`, answered `404 not-found`.
- **A tracked session that cannot take the line** is `ErrSessionUnavailable`, wrapping the cause:
  no pane to read (its tmux session is stopped or not yet restored), or nothing listening on the
  socket. The route answers `503 session-unavailable` with that cause in `detail`, the one worker
  problem that carries one ([../api/problem-json.md](../api/problem-json.md)).

`Manager.DeliverMessage` reads the registry under the manager's mutex and reaches tmux and the
socket off it. `server/inbox_route_test.go` drives the real route through the coordinator and the
manager to a Unix listener: the exact line, every answer, a `401` without the token, and the route's
absence from the localhost mux.
