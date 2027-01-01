# The headless session engine

The worker runs a **second session kind** beside the tmux/interactive registry (`session.Manager`): a
**headless** session drives a `claude` subprocess over **stream-json stdin** and holds session state
across calls, so autonomous maintenance can drive a Claude conversation with **no human attached**
(D149). It is a Go reimplementation of the core of `claude_session.py`, a retired Python session
driver last in-tree at commit `8e6514b` — a genuinely different I/O model from tmux (stream-json vs a
TTY), so the two kinds share lifecycle bookkeeping but **not** the driven process.

The engine lives in **`internal/headless`** (`Engine`) — a pure, in-process package that wires no HTTP
routes itself. Its front doors reach it through the cross-kind Drive coordinator (`internal/drive`,
which composes this engine + the tmux manager behind the shared name authority): the token-protected
surface-③ mux and the unauthenticated localhost sub-path mount the drive routes (the SSE framing of
the response stream is D150 — see [../api/surface-3.md](../api/surface-3.md) and
[../api/localhost-subpath.md](../api/localhost-subpath.md)); the `kc session` CLI (a later slice-075
task) dials the localhost sub-path. This doc is the engine; the wire surface is `api/worker-api.md`.

## The session model — queue-less, one turn in flight

- **Status** ∈ `idle | busy | interrupting | ended | error`. (The contracts enum also carries
  `starting`, which the worker never assigns — no snapshot ever reports it.) `Create` registers a
  session **directly as `idle`** with no subprocess spawned yet (it allocates the session's two empty
  on-disk files, the condensed log and the raw file, and returns a status snapshot; `sessionId` is
  the conversation the session is bound to — the `resume` id when the request carried one, else
  empty until the first turn mints one).
- **`Send` has no queue.** A `send` to an `idle` or `error` session starts a turn: it flips status
  to `busy` **synchronously** before returning, then runs the turn on a goroutine (the send/response
  split). A send to a session with a turn in flight returns `ErrBusy` (the HTTP layer maps it to
  **409 `session-busy`**) — never an enqueue — save one that opts in with `midTurn` while that turn
  still takes messages in, which joins the turn rather than waiting for another
  ([below](#an-opted-in-message-joins-the-turn-in-flight-d306)).
- **A turn** spawns a fresh `claude` (`--resume <id>` whenever the session is bound to a
  conversation), delivers the one stream-json user envelope on stdin (**left open** so the harness
  re-invokes the model when backgrounded sub-agents/Bash finish), streams stdout into the raw file
  and through the condenser into the condensed log, detects the terminal `result`, then closes
  stdin + reaps. The subprocess does **not** stay warm between sends — continuity is `--resume`.
  Two other kinds of user message are written into the same open stdin: the worker's own system
  interaction with the session, the **nudge** (below), and each opted-in message the turn takes in.
- **One conversation id, not a requested/observed pair.** The engine holds a single `sessionID`: the
  create's `resume` id seeds it, and the last id a turn's stream reports overwrites it. So a create
  that resumes is bound from the moment of create and reports that id on its snapshot and on the
  list; a resume the binary could not honour, or a `/clear` that re-mints the conversation,
  self-corrects on the turn that discovers the new id.
- **`Interrupt`** kills the in-flight turn's process (`interrupting → idle`) and resolves the turn
  as `interrupted`; an opted-in message taken in and not yet written goes with it. It is a no-op on an
  idle session.
- Every turn resolution increments a **monotonic turn counter** and buffers one **result event**
  (turn + text + `isError` + `interrupted`), retained until the next `send` or `end` so a
  late/reconnecting reader still gets it. Its text is the **whole turn's**: one prompt emits several
  `result` events (below), and every text they carried is joined in stream order, separated by a
  blank line — so a close-out the model wrote before the turn backgrounded a wait reaches the driver
  instead of being overwritten by the last re-invocation's reply. The worker's own system
  interactions with the session stay out of the join: a result that closes the turn known to answer
  the nudge is left out whole, and so is any result whose whole text is `WAITING` once a nudge has
  been written. Where the stream cannot tell the nudge's turn from a delivery's, its text is kept,
  because a delivery's text dropped is part of the answer lost. A result with no text contributes
  nothing to the join, and `isError` is the **last** result's alone, omitted or not, because it
  reports how the turn ended (`turnResult`, `turn.go`).
- **A turn's context dies with the turn.** Resolution cancels it, and the paths that end a turn from
  outside — `Interrupt`, `End`, the idle reaper — cancel it themselves, so the spawn's
  cancel-kills-the-process watcher goroutine returns with the turn rather than parking on
  `<-ctx.Done()` for the daemon's lifetime, holding its process object. By resolution the process is
  already killed and drained and the kill is once-guarded, so waking the watcher costs a no-op.

Every turn's argv opens with the same fixed prefix — `claude --print --verbose
--dangerously-skip-permissions --input-format stream-json --output-format stream-json
--include-partial-messages` — and the per-session create knobs append to it. The partial-message
flag adds the `stream_event` lines the raw file keeps (below); the condensed log and the message
lines are built without them. `--replay-user-messages` is never passed, so stdout never echoes a
sent prompt or the worker's nudge.

`--agent`, `--model`, and reasoning-effort are first-class on `Create` and reach the spawned argv.
Reasoning-effort maps to the installed binary's **`--effort <level>`** flag (the `claude` binary has
no `--reasoning-effort`; verified against `claude --help`) — the `reasoningEffort` create field / the
`--reasoning-effort` CLI knob translate to it. The process env drops `CLAUDECODE` so the nested
`claude` is not detected as running inside Claude.

`disableSlashCommands`, `strictMcpConfig`, `enableCrossSessionMessaging` and `mcpConfig` are
first-class on `Create` the same way. They are held on the session and re-read at **every** turn's
spawn rather than baked into the first turn's argv. `disableSlashCommands` and `strictMcpConfig`
carry `claude`'s two same-named flags, each emitting a bare flag when true and nothing when false;
each `mcpConfig` entry emits its **own** `--mcp-config <value>` pair, in order and with duplicates
kept, and those pairs come **last** in the argv so `claude`'s variadic parsing of that flag has no
following entry to swallow. A value is a filesystem path or inline JSON, and nothing below `claude`
itself validates it.

In a `fleetAdmin` environment the engine **prepends** the worker's own adapter registration to that
list on every turn, so a session created with no `mcpConfig` at all still spawns one pair and a
headless session reaches the fleet exactly as an interactive one does
([../../../docs/platform/fleet-admin.md](../../../docs/platform/fleet-admin.md)). It is computed per
turn from `env.json`'s flag rather than held on the session, so it cannot go stale against the pod.
An empty `mcpConfig` therefore emits no pair only where the environment holds no fleet reach.

`strictMcpConfig` keeps the prepended registration (D300): it passes `claude` its flag and nothing more, and
`claude` keeps what arrives as `--mcp-config`. What it costs the session's MCP reach is in
[../api/mcp-server.md](../api/mcp-server.md). `disableFleetAdmin` is the one way a granted
environment's session gives up the fleet tools, and it gives up the credential too (D295): every
turn spawns without the prepend **and** without `KUBECODER_MCP_URL` and `KUBECODER_MCP_TOKEN` in
`claude`'s environment. The two knobs are independent, so a closed MCP set without the fleet takes
both.
The environment's other sessions keep their reach, and neither knob adds a registration where
`env.json` grants none: a create can narrow what a session reaches, never widen it.

### A boxed session

`sandbox`, `sandboxWritableDirs` and `sandboxReadOnlyCwd` — any one of them — run every turn's
`claude` in the write-scope box ([../sandbox.md](../sandbox.md)). `Create` resolves the scope once
(`resolveScope`): the writable roots are the cwd, `$HOME`, `/tmp` and each `sandboxWritableDirs`
entry, except that `sandboxReadOnlyCwd` makes the cwd the scope's one read-only root. Each root is
resolved through its symlinks and listed once. A create the worker cannot hold creates nothing —
`ErrSandboxUnavailable` on a pod whose `env.json` carries no `sandboxAppArmorProfile`,
`ErrInvalidScope` for an entry that is not an absolute path to an existing directory, a cwd that
does not exist, a read-only cwd that is also a writable root (named by what put it there: `$HOME`,
`/tmp`, or the entry as given, compared after resolution), or a scope `Scope.Validate` refuses. The
statuses they answer are [worker-api.md](../../../docs/api/worker-api.md#create-a-headless-session)'s.
An unboxed create leaves its cwd unchecked, and a missing one fails the first turn's spawn instead.
A `$HOME` or `/tmp` that will not resolve is an internal error rather than a refusal.

The scope is held on the session with the two things built from it at create: its
`KUBECODER_SANDBOX_SCOPE` entry and its turns' `--settings` value. Every turn's spawn builds a fresh
box from it — `osSpawn` calls `sandbox.Start` in place of `cmd.Start()` — so a root gone or moved
since create fails that turn as a spawn error naming it, never an unboxed run and never a narrower
scope. The turn's environment carries the scope entry, which wins over the pass-through and the
inherited environment alike.

A boxed turn passes `claude` one `--settings` value (`boxSettings`) — the flag is taken once — that
carries the write-scope hook's `PreToolUse` registration beside the cross-session refusal below, or
alone where the session enabled cross-session messaging. The hook rides that value and never the
managed settings, so it exists in boxed turns alone and the managed registrations
([../setup/claude-launch.md](../setup/claude-launch.md)) are the same in every session.

### A headless session refuses inbound peer messages (D241)

`enableCrossSessionMessaging` is the fourth knob and the odd one out: its polarity is **inverted**,
so `false` — the zero value, and what an absent create field means — is what emits something. Every
turn of such a session carries

```
--settings {"crossSessionInbound":"refuse","permissions":{"deny":["ListAgents"]}}
```

between the two booleans and the `--mcp-config` pairs, which is where it has to sit: the pairs stay
last. Setting the knob true suppresses the payload and restores Claude Code's own peer messaging. A
boxed session's turns carry the payload inside their one `--settings` value, beside the write-scope
hook ([A boxed session](#a-boxed-session)).

The default exists because the headless turn model assumes every turn starts with the session's own
`send`. An inbound peer message to an idle `-p` session starts an unsolicited turn nobody reads, so
inbound is refused and `ListAgents` — peer *discovery* — is denied. Interactive tmux sessions are a
different launch path and keep the feature.

Two properties of the payload are load-bearing:

- **`crossSessionInbound` takes exactly `accept | hold | refuse`, and an invalid value is dropped
  silently** rather than rejected, so a typo would disable the protection with nothing red. The
  payload is therefore pinned by parsing it and checking the value against that set, never by
  comparing strings. The deny rule is not bypassed by the `--dangerously-skip-permissions` this argv
  always carries.
- **`SendMessage` is deliberately NOT denied.** The same tool serves a session's own resumed
  sub-agents, and denying it would take those away too. So the protection is on the *inbound* side
  only: an agent that learns a peer's name some other way can still send to it. That softness is
  accepted, not overlooked, and the pin reds if the carve-out is tidied away.

A sub-agent the session resumes this way runs again, and the turn holds for it exactly as for a
fresh dispatch. The resume is read off the session's own `SendMessage` result — the
`resumedAgentId` of a tool result whose record carries no `parent_tool_use_id` — never off the
call's `to`, which is the agentId or, where the Agent tool offers its `name` parameter (only with
agent teams enabled), a name. It re-opens that id as a running, deliverable task until a
`task_notification` carrying the `SendMessage` call's `tool_use_id`, which is what the resumed run's
own notification carries: one carrying any other is an earlier run's and never closes the resumed
run, though the first an id gets still charges its delivery. The `task_started` a resume also emits —
the same id, under the `SendMessage`'s `tool_use_id` — is not the signal, and a start for an id
already notified stays dropped. While held, the resumed agent is a running task to everything below:
a nudge names it by the description its dispatch gave it, and a resume that never notifies parks the
send as a fresh dispatch that never notifies does. `headless_subagents_resumed.jsonl` is the capture
the rule is read from.

A `--settings` `permissions` rule loses to a policy-settings tier that sets
`allowManagedPermissionRulesOnly`. The policy render does write a managed-settings file at that
tier ([../setup/claude-launch.md](../setup/claude-launch.md), D235) — but it carries `hooks` and
nothing else, written whole at every pod start and read-only to the dev container, so this payload
wins both its keys. A managed-settings key the render later adds would defeat it silently.

### An opted-in message joins the turn in flight (D306)

A send that opts in — `Send(name, message, midTurn)` with `midTurn` set, the wire's `midTurn`
([worker-api.md](../../../docs/api/worker-api.md#send-a-turn)) — to a `busy` session is taken into
the turn in flight rather than refused, the way claude.ai gets a message into a remote session that
is working. To an `idle` or `error` session it starts a turn like any send. The opt-in leaves a plain
send's refusal in place for every caller that counts on it: `kc session send` and the timer runner
never opt in.

**When the turn takes it.** The send that starts a turn makes the session **joinable**, and the turn's
own decision that it is over (`decideOver`) clears that under the engine's lock, so a message is
either taken in before that decision and answered in the turn, or refused `ErrBusy` after it — a 202
is never a write into a process the worker is ending. A message taken in (`joinLocked`) wakes the
turn, which writes it at once. The decision is made at each of the turn's three ends: a terminal
`result`, the quiet window, EOF. At a `result` that is not an error, or at the quiet window, a
message taken in and not yet written is written instead and the turn goes on to collect its answer;
an errored `result` or EOF ends the turn whatever it took in, as a failed spawn does, its result
reports that end, and an unwritten message is not delivered. An `interrupting` session refuses an
opted-in send, and so does a `busy` one whose turn has decided it is over and not yet resolved.
Nothing is held for a later turn: a refused message is the sender's to send again.

**How it is written.** Each message goes into the turn's open stdin as a stream-json user envelope
marked as its user's own at the top level, beside `type` and `message` (`humanEnvelope`):

```json
{"message":{"content":"…","role":"user"},"origin":{"kind":"human"},"type":"user"}
```

The condensed log carries a `[received]` line for each message written, its text cut to 80 runes
(`receivedLine`), which replays as a `log` frame as the `[nudge]` line does. The opening prompt and
the nudge are written unmarked (`userEnvelope`). The mark is a field read out
of Claude Code's source, the one exception to the worker's rule of taking the blunt option over one
keyed on such a field ([../../CLAUDE.md](../../CLAUDE.md), *Fail-safe over CLI internals*), because
the feature has no blunt option: `claude` takes an unmarked message in all the same, but in the
probes behind this decision (`claude` 2.1.330, Haiku) the model treated it as untrusted and ignored
it, and acted on the marked one. Other models are unverified. The stream shows no difference between
the two, so a `claude` that stops honouring the mark would go unnoticed in use; the message captures
are where it shows ([../claude-shim/goldens.md](../claude-shim/goldens.md)), because `capture.sh`
refuses a run whose transcript does not record the message taken in as its user's own.

**What the turn owes for it.** Stdout carries nothing of a written message (`--replay-user-messages`
is never passed), so the stream cannot tell the two ways `claude` takes one. Written while the turn
is under way, it is taken in at the next tool result and answered in the turn's own `result`. Written
after the turn's last tool result, the turn ends on its `result`, `claude` opens a turn of the
message's own on `system`/`init` at once, and that turn's `result` answers it. Each message written
therefore charges the turn one more `result` (`turnTracker.message`). A turn of the message's own pays
the charge, and its text joins the reply. A message taken into the running turn leaves it unpaid,
and the quiet window releases it, so the turn's result arrives about 30 s after `claude`'s last line
— once per turn, however many messages it took in. Only the transcript tells the two cases apart (a
`queue-operation` `remove` with reason `absorbed_mid_turn` for the first), and the 30 s is the price
of not keying on that undocumented record; an under-charge would close stdin under a message's own
turn and lose its answer.

**Beside the nudge.** A message written into the turn known to be the nudge's ends that turn being the
nudge's, so what the model says after it is kept in the reply, the message lines and the raw file;
what that turn emitted before the write stays left out. A turn that opens while a message's charge is
outstanding owes two results or more, so it is never taken for the nudge's. A `WAITING` result stays
out of the reply and the message frames after a message as after any nudge, and its raw line is kept,
untagged.

## The condensed log, the raw file + the response stream

Turn output is **condensed on disk**, not a ring buffer. The ported `streamProcessor` maps stream-json
events to human-readable lines with elapsed stamps (`[init] Session started …`, `[tool_use: …]`,
`[result] Done (2.5s): …`) — a `result` line carries its own text, truncated to 80 runes, under
`Done` and `Failed` alike, so the log never disagrees with the reply the turn carries; a textless
result keeps the bare `Done (…)`. The ported `turnTracker` tells a genuinely-**terminal** `result`
from the **background-yield** boundaries one prompt emits — it counts the results a turn still owes,
the model's own plus one **delivery turn** per completed background task the CLI has to wake the
model with, one for each nudge the worker writes (below), and one for each opted-in message written
into the turn ([above](#an-opted-in-message-joins-the-turn-in-flight-d306)), so a completion queued
mid-turn is never reaped with the process. The log
**accumulates across turns** so byte offsets are monotonic; the 1h reaper (and `end`) deletes it.

Which completions owe a turn is read off `task_started` and `task_updated`, and a resumed
sub-agent's off the resume's result (above). A **backgrounded** task's
tool_result was already answered, so its completion cannot ride on it and the CLI has to wake the
model with a turn of its own; a foreground task's completion **is** its tool_result and lands inline.
A foreground task the CLI moves to the background while it runs — a Bash call that hit its timeout —
arrives as `task_started` with `is_backgrounded: false`, then `task_updated` with
`patch.is_backgrounded: true`, and is deliverable from then on; no patch makes a task undeliverable
again. And a task a **sub-agent** owns is delivered into that sub-agent, never into this turn, moved
or not. Each deliverable task's notification charges one delivery turn when it lands, on either side
of the model's `result`, so a turn that ends with N backgrounded tasks in flight owes N delivery
turns.

The charge is blunt on purpose. The notification's `status` is never read, `stopped` included,
because a stopped task can still be followed by a delivery turn (a memory-pressure reap, a stopped
sub-agent holding a result) and the stream cannot tell which. A completion the model consumes inside
its running turn — a blocking `TaskOutput`, a notification landing during another tool call — gets
no delivery turn of its own, yet is charged one, because nothing the stream carries tells it from a
completion that will be delivered. An over-charge costs the quiet window's 30 s; an under-charge
closes stdin with a delivery queued and loses part of the answer.

A turn can therefore end owing a delivery the CLI never sends, and nothing else would resolve it:
stdin is held open by design, so the process does not exit and no EOF rescues the session. `runTurn`
bounds that **one** ambiguous end — a `result` has landed and no turn has opened since, nothing is
still running, and a `result` is still owed, for a delivery or for a message the running turn took
in — by resolving the turn after `deliveryQuietWindow` (30 s) of silence, with the warning `headless
turn resolved on the delivery quiet window`. The window arms on the last `result` even when
bookkeeping trails it: `task_updated`, `background_tasks_changed`, `rate_limit_event`, and the
`command_lifecycle` with `state: completed` that closes a wakeup's turn after its result. Only a
turn's own events disarm it — its opener (`system`/`init`, or the `command_lifecycle` with `state:
started` a wakeup's turn emits ahead of its `init`) and the conversation's messages (`assistant`,
`user`, `stream_event`) — and it stays disarmed until that turn's `result`. An event of any other
type counts as bookkeeping, because one that disarmed the window would leave a charged delivery
holding the turn open for good. It is **not** a turn timeout: a turn with work still running is
never in that state, because a live task heartbeats `task_progress` into the same stream; the wait
restarts on every line the process emits; and the next turn's opening event disarms the window
outright. The margin comes off the captures, where the whole delivery turn takes seconds.

A task the model leaves running is the other hold, and it gets **one nudge**. When a `result` —
the model's own or a delivery turn's — leaves running a task no earlier nudge named, and the stream
then emits no line at all for `nudgeQuietWindow` (60 s; any line restarts the wait), the worker
writes one user message into the open stdin. It names each such task by its `task_id` and its
`task_started` `description`, and asks the model to stop any it no longer needs with TaskStop or to
reply `WAITING`; the text is `capture.sh`'s `NUDGE`, the one the nudge captures were driven with. A
background Bash emits nothing while it runs, so it is nudged at 60 s; a running sub-agent streams
`task_progress` and in practice never is. A task is named at most once, so a model that keeps one is
taken at its word: no worker-side kill, cap or turn timeout exists. A kept command is still bounded
by Claude Code itself, which since 2.1.285 stops a headless session's background command 30 minutes
after it entered the background, or at the `timeout` the model passed with `run_in_background` (at
most 2 hours), and wakes the model with a delivery turn that reports the stop. A kept sub-agent has
no bound but the caller's timeout. The nudge's turn is charged like a delivery, so its result never pays for a
completion notified inside it: a task the model stops there is charged like any other, and the send
ends on the quiet window after the nudge turn's result. A nudge the CLI folds into a turn already
starting leaves that charge unpaid, and the quiet window releases it too. The turn known to be the
nudge's is the first to open after it on `system`/`init` with nothing else owed; a wakeup's turn
opens on `command_lifecycle`. The condensed log carries a `[nudge]` line naming the tasks.

Beside the condensed lines, the log holds one **message line** per main-thread assistant message that
carries text (`messageSettler`, `message.go`): the message's whole text, which the 80-rune `[text]`
line cuts; that line stays where it is. A message line is `[message] ` followed by the JSON of the
text, the `final` flag and the turn, so a text of any length and any newlines is one line, and no
condensed line opens on that prefix, because every one opens on its elapsed stamp. The unit is the
message, not the stream-json event: Claude emits one `assistant` event per content block, and the
blocks of one message share its `message.id`, so a message's text blocks are gathered under that id
and its line is written once — save a text block after the message's own tool call, which has
settled it: that block gets a line of its own. A sub-agent's messages (`parent_tool_use_id` set) get
none, as they get no condensed line.

A message is **final** when its text is a `result`'s text, the text that joins into the turn's
reply. Assistant events carry no stop reason, so finality is known only from a later event, and a
message's line is written when the event that settles it arrives: the message's own tool call
settles it not final, the `result` carrying its text settles it final. A result can trail its message
past later messages — in `headless_subagents.jsonl` the result of "four dispatched" lands after the
next main-thread message — so a result settles the oldest held message whose text is its own.
Messages still held when the turn ends (an interrupt, an exit without a terminal result, the quiet
window, or the terminal result itself) settle not final, before the turn's result is buffered. A
line is written the moment its message settles, ahead of the settling event's own condensed lines,
so lines come in settle order: the order the messages were written, except where a later message
settles by its own tool call while an earlier one still waits for its result. One send can carry
several final messages; only the turn's `result` says it is over. A message line carries the number
its turn's result will carry.

Message lines follow the reply's rule for the worker's exchange with the session: a message whose
result the reply leaves out is left out, as is every message of the turn known to be the nudge's,
however it settles, and any message whose whole text is `WAITING` once a nudge has been written.
Where the stream cannot tell the nudge's turn from a delivery's, the message is kept.

Beside the condensed log each session keeps a **raw file** (D291): `claude`'s stdout as it printed
it, one line per stdout line, verbatim — the partial-message `stream_event` lines, a blank or
non-JSON line, and what the process prints after its terminal `result` while it is drained, which
reaches the raw file alone. It is the data a client renders a native chat view from, and it is kept
on disk rather than sent live only, so a late open or a reconnect replays the deltas as well. It
leaves out one span: the main thread's lines of the turn known to be the nudge's, from the opener at
which the tracker identifies that turn up to its `result` (`turnTracker.observeLine`), which stays
(below). That is decided **by position** as each line arrives, because a `WAITING` reply cannot be
told from its first delta, so no content is judged and the reply's other rules do not reach the raw
file: a `WAITING` outside the nudge's turn, and a turn the tracker cannot tell is the nudge's, are kept
whole. Inside the span two kinds of line stay: `claude`'s task-status notices (`system` lines
`task_started`, `task_progress`, `task_updated`, `task_notification`, `background_tasks_changed`),
without which a reader would show a task the nudge stopped as running for good, and a sub-agent's
own lines (any carrying a `parent_tool_use_id`), which are that sub-agent's transcript rather than
the exchange. A line inside the span that is not stream-json is dropped. Neither a sent message nor
the nudge is ever a line of the file: `claude` prints neither. The tracker is the turn's own, so a
send that ends inside the nudge's turn — an interrupt, an exit — leaves the next send's lines whole.
`appendLog` writes a stdout line to the raw file and its condensed lines to the log in one critical
section, each file advancing its own cached size, so the raw file's byte offsets are its own and,
like the log's, monotonic across turns.

**The nudge turn's `result` line stays, its frame tagged (D301).** The line carries the run's
cumulative `modelUsage` and `total_cost_usd`, so a client that reads a run's figures off its last
`result` line would, without it, under-count a run that ends by answering the nudge, by that turn's
own calls. It goes into the file verbatim like any other line; what marks it as the worker's
exchange, for a client to hide, is a `tag: nudge` field on its `raw` frame, between `id:` and
`data:`. The tag sits beside the line rather than in it, so the file stays `claude`'s bytes alone
(D291) and the frames' offsets count nothing else; and it is a field of the `raw` frame rather than
an event of its own because an SSE client ignores a field it does not know, so a reader unaware of
the tag takes the frame as any other. It marks that one line: a `WAITING` result outside the nudge's
turn, and the result of a turn the tracker cannot tell is the nudge's, go untagged. `appendLog`
records the offset after each tagged line (`sessionState.rawNudge`) in the critical section that
appends the line, and a stream takes that list under the lock it reads the file's size under, so no
frame is read before its tag; each frame's offset is looked up in it, so the tag is on the frame
live and on every replay alike. The list is held in memory, not on disk beside the file: a headless
session does not outlive the worker process, and the boot sweep deletes its files (below).

The response is delivered as a **replayable event stream**, not a JSON return
(`Engine.StreamResponse(ctx, name, waitMs, offset)` over the condensed log, D150, or
`Engine.StreamRawResponse` over the raw file → a channel of typed `Event`s the HTTP layer frames as
SSE; one loop serves both):

- **`log` events** are emitted **unconditionally**, each carrying its condensed line and the on-disk
  **byte offset after that line**. The stream first replays the log from `offset` (0 = from the
  start), then live-appends, so a reader that reconnects with its **last-seen offset** resumes exactly
  (no gap, no dup).
- **`message` events** are the message lines replayed the same way: each carries one message's whole
  text, its `final` flag, its turn and the byte offset after its line, so a reconnect by offset
  carries the same message frames, flags included. Every message frame of a turn precedes the turn's
  `result` event.
- **`raw` events** are the raw stream's alone, one per raw-file line: the line as `claude` printed
  it, the raw file's byte offset after it, and on the nudge turn's `result` line its tag. A raw
  stream carries no `log` or `message` event, and an offset from one file means nothing in the
  other. The drained post-terminal lines are written before the result is buffered, so every raw
  line of a turn precedes its `result` event.
- a terminal **`result` event** carries the monotonic turn and ends an **unbounded** stream (`waitMs`
  omitted — the CLI path). If the turn already finished, the stream replays its file then delivers
  the **buffered** result immediately.
- **`waitMs` present** bounds the stream: it ends at the deadline with a non-terminal **`incomplete`**
  marker carrying the current `HeadlessStatus` (the MCP re-poll path).
- the `ctx` ends the stream promptly on client disconnect.

A stream reads its file `streamReadChunk` (64 KiB) at a time (`logStore.eachLine`), so a replay
from offset 0 of a long session never allocates the range whole; a line longer than a chunk is
gathered whole before it is framed.

`get_log(head, tail)` is a bounded read of the condensed log — **condensed lines only: never raw
JSON, never a message line**, and head and tail count condensed lines (the MCP `get_log` tool). The
raw file has no reader but the raw stream. The whole text reaches a condensed-stream client only as
a `message` event; `kc session send --verbose`, which prints the `log` events, stays condensed too.
Reconnect uses the frames' offset, so there is no `totalLines` cursor.

### The R-047 reader

The engine reads stdout with a **dedicated goroutine that loops draining every complete buffered
line** (`streamLines`). This bakes in the R-047 lesson: it must **not** reproduce
`claude_session.py`'s hang, where a `select` on a buffered `TextIO` + one `readline()` per readiness
strands the terminal `result` line in the buffer when a single OS read pulls the final assistant event
**and** the `result` together. A regression test drives a one-read reader that returns both lines at
once and asserts both surface.

## The 1-hour idle reaper

`ReapIdle` (driven by `RunReaper` on a 1-minute tick; unit-tested with an injected clock) reaps a
session idle for **≥ 1 hour**: process teardown + drop the list entry + delete the condensed log and
the raw file + release its name. **Any request resets the idle clock** (create / send / open the
response stream / get_log / status / interrupt), as does turn activity; a `busy`/`interrupting` session is **never
reaped mid-turn**. The same clock is the session's `lastActivityAt` on every view and snapshot, and
its half of the environment's last use ([../env-use.md](../env-use.md)), so a read moves both.
Errors are logged-and-continued (a background-loop swallow, per code-style).

## The engine pokes the controller

The engine holds the shared payload-less `status-changed` closure (`statusSignal`, wired once from
`main.go` through `SetStatusSignal`) and fires it wherever it knows the env's session **set** moved,
a turn started or was interrupted, or a turn resolved: `Create`, `Send` (after the flip to `busy`; a
refused send, and one the turn in flight takes in, pokes nothing), `Interrupt` (only of a `busy`
turn), `End` (a no-op `End` for an unknown name pokes nothing), `finishTurn`, and **once per
`ReapIdle` sweep that actually reaped**. The three turn sites are the moves of a view's
[`working`](working.md), so a turn pokes at its send and again at its resolution. `appendLog` fires
nothing — a poke per streamed chunk would be a storm. So a headless session reaches the controller
on the same terms an interactive one does, and `/status` carries it
([../api/notifications.md](../api/notifications.md)).

Teardown (`End` and reap) sets a **`detached` generation flag** on the session under the lock
**before** it deletes the session's two files and releases the name. An in-flight turn goroutine
still holds the old `*sessionState` and keeps draining its dying process (up to the `killGrace`
SIGTERM→SIGKILL window), so `appendLog`/`finishTurn` check that flag and become **no-ops** once set —
otherwise the orphaned turn would recreate a just-deleted file (`logStore.append` re-creates on
`O_CREATE`) and, if a fresh `Create` reused the freed name, write into the **new** session's files and
desync their offsets. Setting the flag before the release guarantees no orphan write can land after
the name is reused.

## Pod-restart non-survival + the boot sweep (D149)

Headless session state is **worker-in-memory (process-lifetime)** — which is about *persistence*, not
about visibility: a headless session is on `/status` and reaches the controller like any other. It is
**not** persisted to the durable `runtime-state.json` registry and does **not** survive a pod
restart — neither the driven
process, nor the list entry, nor its on-disk files. A restart is the extreme "not warm"; the durable
registry's restore semantics are tmux re-launch/re-attach, which have no meaning for a streamed-stdin
process with no attach and no resumable running turn. A caller re-establishes continuity by creating a
new headless session with `resume=<sessionId>` (held from the create snapshot or a prior result
event).

A session's two files, `<name>.log` and `<name>.raw`, live in a **dedicated subdirectory** under the
private state dir
(`session.HeadlessLogDir()` = `<stateDir>/headless-logs`), kept out of the state-dir root whose **sole**
durable occupant is `runtime-state.json`. On boot, `headless.SweepLogs()` deletes everything in that
subdir — any file there has no live in-memory session by definition — targeting **only** that subdir,
so it can never touch or race the durable registry.

## The single cross-kind name authority (D149)

Names stay unified `claude`, `claude-2`, … across **both** kinds (the round-1 disjoint headless
namespace was rejected). `session.NameAuthority` is the one allocator: `Allocate(mode)` reserves the
lowest-free name over the **union** of the durable tmux registry rows **and** the live reservations,
under one lock; `IsHeadless(name)` is the dispatch check; `Release(name)` drops a reservation on
`end`/reap. Because both kinds reserve through this one lock, a headless create and a tmux
`Manager.Start` can never be handed the same name and there is no TOCTOU race between two separate
locks. The engine takes its allocation from this authority and never mints names behind an independent
lock; the tmux `Manager.Start`/dispatch/list wiring onto the same authority instance, and the unified
cross-kind list, are the later HTTP-layer task's seam (this engine exposes `ListViews()` carrying
`mode = headless` for that merge).

## The shared-credentials hazard (surface, no code change)

Every headless turn is a fresh `claude` subprocess reading the pod's `~/.claude/.credentials.json` —
the single ZFS-shared file across all env pods (D061 shared home). Anthropic single-use-rotates the
refresh token, so concurrent `claude` processes across pods can rotation-race that one file
([shared-home.md](../../../docs/platform/shared-home.md#what-sharing-one-home-means)). The engine
introduces **no new credential path** — each turn reads the same shared file exactly as
interactive/tmux sessions do — but it raises concurrency by fanning headless drivers across env
sessions. There is **no code mitigation in this slice** (credential management is shared-home/ESO
territory); the operational mitigation is to keep a single signed-in env for auth-dependent flows and
avoid fanning headless drivers across many envs during a credential-sensitive window.

## Testing

The engine is unit-tested by driving it directly (as `test_claude_session.py` drove the Python core):
the condenser event→line mapping + elapsed stamps; the turn-tracker's terminal-vs-yield cases, over
the committed captures of the real binary as well as authored streams; the
R-047 one-read regression; the status machine (synchronous busy flip, send-to-busy, interrupt→idle,
turn increment + buffered result); the opted-in send (`engine_midturn_test.go`: the envelopes against
the ones the message captures were driven with, a message taken into the running turn at the
captured position, several waiting one quiet window, a late one answered by a turn of its own, an
idle or errored session starting a turn, the two busy refusals, a message taken in at the terminal
`result` or the quiet window counted in the turn, the send racing the turn's end, and the nudge rules
after a message); the response stream (unconditional logs → terminal result, offset
reconnect, buffered-result replay, bounded `incomplete`, ctx cancel, offsets == on-disk byte
positions); the message frames over the captures (one per message, held until settled, the final
flag, the nudge rule, replay by offset); the raw file over the captures (verbatim, the nudge's turn
left out short of its result, with its task notices and spliced-in sub-agent lines kept, a send
ending inside that turn leaving the next whole and untagged) and the raw stream (replay equal to the
file, reconnect at every frame, the nudge turn's result the one frame tagged, live and on every
reconnect, no tag on a stream without a nudge, the worker's result last); chunked reads; head/tail
reads; the reaper (injected clock — request resets, ≥1h reaps, busy skipped); the boot sweep
(orphans deleted, the sibling registry untouched); and cross-kind name coexistence. The process
supervisor is exercised against a real controlled binary (`sh`) for spawn/stdin/stdout/kill.

The end-to-end path is in the ordinary `go test ./...`: the engine spawns the `claude` shim through
the real `osSpawn`, and the fake behind that seam is held to the same scenario set the real spawn is
([../claude-shim/in-the-suite.md](../claude-shim/in-the-suite.md)). What stays a live-cluster
validation-boundary concern is the real binary's own behaviour, the shim being a reimplementation.
