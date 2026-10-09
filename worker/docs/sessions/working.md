# The `working` verdict on every session view

Every `SessionView` carries a required `working`: whether the session is working right now. It is
one verdict for both session kinds, taken when the list is served and never cached, and it is what a
caller asking "is this environment busy?" reads. The controller's timer run is one such caller
([runs.md](../../../controller/docs/timers/runs.md)). The field's wire rule is the contract's
([worker-api.md](../../../docs/api/worker-api.md#sessions-surface-③)).

## D269 — a session is in use only while it is working

Working means Claude is busy with something its session started and has not finished. For both
kinds that is a turn in flight. For an interactive session it also covers a finished turn whose
harness-tracked background shell is still running. Nothing else is use: not an idle session, not one
parked on the operator's answer (`waiting`), and not an attached tmux client. A terminal left open on
a session nobody is driving holds nothing up, so a timer may run beside it. Timers use this verdict,
read live, and nothing more.

## Interactive: one status-directory snapshot per list

`Manager.listViews` is the shared body of `List` (surface ③, and `/status` through it) and
`ListLocal` (the localhost list). It first takes the locked snapshot of registry rows and tmux
liveness (`listTargets`). Then, off the lock, it takes **one** snapshot of Claude's status directory
(`listClaudeActivity`) and consults it for every row.

A row is working when its tmux is alive (`state: running`) and the newest status file carrying its
registry `sessionId` reads `busy` or `shell`. That is the restore nudge's evidence, read by the same
code under the same matching and allowlist rules
([restore-nudge.md](restore-nudge.md#the-evidence-claude-codes-own-status-file)). A row with no
recorded `sessionId`, or with no usable file, is not working; every degradation is that harmless
miss.

**The list path reads quietly.** `claudestatus.go`'s `scanClaudeActivity(home, level)` sits under
two wrappers:

- **The restore path's `readClaudeActivity`** logs each degradation at Warn and a summary at Info,
  and `evidence` logs each row's verdicts.
- **The list path's `listClaudeActivity`** logs each degradation at Debug with no summary, and
  `isWorking` logs nothing. A status-less file is a shape live `claude` processes write, and the
  directory is the fleet's shared one, so a Warn per degraded file would repeat on every list
  served.

There is no warn-once memo, so the restore path still shows a format drift at every pod shutdown
and boot.

**The cost** is one directory listing plus one small read and parse per file, on every list. The
directory lives in the fleet's shared home (D061) and holds a file per live `claude` process in
every env pod. So the cost grows with the fleet's live processes, not with this env's sessions.

## Headless: a turn in flight

`Engine.ListViews` sets `working` while the session's status is `busy` or `interrupting`: a turn in
flight, including one being interrupted ([headless-engine.md](headless-engine.md)).

## Mid-turn: the environment's narrower verdict

Whether anyone is using the environment at all is a different question, and its answer counts a turn
only while it is **in flight** ([../env-use.md](../env-use.md), D287). So `claudestatus.go` reduces
each session's newest status file to two verdicts, `claudeVerdict{working, midTurn}`: `working` for
`busy` or `shell`, `midTurn` for `busy` alone. A background shell its finished turn left running is
working and not mid-turn; `waiting` is neither. The capture points record the pair on the registry
row as `wasWorking` and `wasWorkingShell`
([restore-nudge.md](restore-nudge.md#the-two-capture-points)), and `Manager.TurnInFlight` reads
`isMidTurn` off one status-directory snapshot, asking tmux only about a row whose status claims a
turn. A headless session's turn in flight is the same `busy` or `interrupting` for both questions.

## The verdict north of the worker

A list computes `working` fresh, but the controller's copy between lists does not. Its worker-status
cache, and the fleet stream's `sessions` frame built from it, move only when the worker pokes
([../api/notifications.md](../api/notifications.md)):

- **A headless session's `working` moves on the engine's own pokes**: a send, an interrupt of a busy
  turn, and the turn's resolution.
- **An interactive session's moves ride its turn-boundary hooks and the registry writes.** A status
  change that fires neither pokes nothing, and the cached value lags until the next poke.

A caller that decides on the verdict reads the list live, as the timer run does.
