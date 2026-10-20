# The `claude` shim: what each mode does

The two modes the shim covers, once an argv has selected one and been accepted
([contract.md](contract.md)): the headless turn loop `--print` selects, the interactive session the
launch line selects, and the command hooks both of them run.

## Headless mode (`--print`)

The SessionStart hooks run once, then one turn per stream-json user envelope on stdin until EOF.
**EOF, not the terminal result, ends the run**: the engine leaves stdin open across a turn and closes
it to end the process ([../sessions/headless-engine.md](../sessions/headless-engine.md)). A line that
does not parse, or that carries an envelope other than `user`, ends the run at 1.

Each turn replays a whole capture, so a second turn emits its own `system/init` — as the captured
background-task turn's own continuation does.

### The scripting table

Two prompt prefixes, selected off the prompt's first word, and nothing more:

- **`!fail`** replays the captured error turn: a terminal `result` carrying `is_error`, and exit 1.
  It is the only turn that ends non-zero.
- **`!task`** replays the captured background-task turn, whose `task_started` / `task_notification`
  pair makes the turn tracker charge a delivery turn, and whose second, unbracketed `result` pays it
  off and resolves the turn.

Every other prompt replays the captured successful turn with **the prompt itself echoed back** as the
model's answer — in the assistant message's text blocks, in their partial-message deltas and in the
`result` — so a caller reading a result can tell its own turn's answer from another's.

## Interactive mode (the launch line)

**The start order is the contract**: the status file, then the transcript's first records, then the
SessionStart hooks, then stdin. Nothing a hook triggers can reach a session that has left no artefact
yet — which is what the worker's own SessionStart reporter depends on
([../setup/claude-launch.md](../setup/claude-launch.md)).

**The status file** is `$HOME/.claude/sessions/<the run's own pid>.json`, replayed from the capture of
a live one with this run's `sessionId`, `pid`, `cwd` and clock. Its `status` is the capture's `idle`
and is never rewritten: the shim answers a turn in the time it takes to append two records, so no
worker read can find `busy` and no shim session ever reads as still working
([../sessions/restore-nudge.md](../sessions/restore-nudge.md)). The file is removed when the run
ends, as the real binary's is.

**A typed line** is, in order: the `stdin` log record, the `UserPromptSubmit` hooks, the turn's
records appended to the transcript — the user record, the assistant record, and the bookkeeping the
capture carries around them ([templating.md](templating.md)) — and the `Stop` hooks, both hook runs
under one freshly minted prompt id. The model's answer and the `ai-title` record are always the capture's; only the
user record's content follows this run.

**Interactive mode writes nothing to stdout.** The artefacts it leaves on disk and the introspection
log ([introspection-log.md](introspection-log.md)) are the whole handshake.

A run ends on stdin EOF or when `Options.Interrupt` closes. Under tmux stdin is the pane's tty and
never reaches EOF, so for a launched session a signal is the only way it ends.

## Hooks

The shim runs **every** command hook registered for an event, through `/bin/sh -c`, with the captured
hook body on its stdin and the run's own `Cwd` and `Env`. Discovery reads two files in scope order —
`Options.ManagedSettingsPath` (`/etc/claude-code/managed-settings.json` for the binary) and then
`$HOME/.claude/settings.json` — and their registrations **merge**: `hooks` is a list-type settings
key whose scopes add rather than the highest winning, which is the property the worker's managed
registration rests on ([../setup/claude-launch.md](../setup/claude-launch.md)). A file that is not
there registers nothing; one that cannot be read or parsed is reported on stderr and skipped.

The events are the three the worker registers in managed settings. An interactive run fires all
three: `SessionStart` once at the start — `source` `startup`, or `resume` when `--resume` named an
id — then `UserPromptSubmit` and `Stop` around every typed line. A headless run fires `SessionStart`
alone. The `PreToolUse` hook a sandboxed turn registers rides its `--settings` value, which the shim
does not read, and the shim runs no tool to fire it on.
Each run's command, exit status and stdout land in the introspection log.

Headless mode also brackets each SessionStart hook in the `system/hook_started` /
`system/hook_response` pair the real binary emits: the replayed capture's own pair is dropped and
re-emitted once per hook this run actually ran. A hook exiting non-zero reports that status and
`outcome: "error"` — the capture holds only a successful hook, so that one value is the shim's own
rather than replayed.
