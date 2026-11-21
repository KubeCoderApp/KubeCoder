# The shim's goldens: captured, never authored

The shim's stream, transcript, status and hook bodies are templated from captures of the real
binary, taken by a committed, re-runnable script — no shape in them is an imagined one, which is what
lets the worker's own parsers be tested against them ([in-the-suite.md](in-the-suite.md)). The one
value the shim authors rather than replays is what a *failing* hook reports, because every captured
hook succeeded ([modes.md](modes.md)). How a capture becomes one run's output is
[templating.md](templating.md).

`internal/claudeshim/goldens/` holds the twenty-four captures, the `capture.sh` that produced them,
and a `provenance.json` recording, per capture, the binary and date it came from and its argv, stdin
and exit status, plus an `env` where the run added variables to the binary's environment. They sit
**beside** the library: `goldens.go` embeds the twenty-four and exports `Golden(name)` plus a
`Golden…` constant per name, so a reader package's agreement test parses the raw capture through
that accessor and the import direction stays one-way. `capture.sh` and `provenance.json` are the
record, not inputs, and are not embedded. The three `PreToolUse` payloads are the one family the
shim never emits — it runs no tool — and are what the write-scope hook's tests decide over
([../sandbox.md](../sandbox.md#the-write-scope-hook)).

| Capture | What it holds |
| --- | --- |
| `headless_success.jsonl` | a successful `--print` turn's whole stdout |
| `headless_error.jsonl` | a turn naming a model the binary does not know: `init`, one assistant message, an `is_error` result, exit 1, no model called |
| `headless_task.jsonl` | one backgrounded `Bash` call, so `task_started` / `task_notification` bracket a non-terminal result |
| `headless_task_midturn.jsonl` | the same call with a shorter sleep and the model told to keep working: the `task_notification` lands *before* the turn's `result`, and the CLI delivers the completion in a follow-up turn of its own |
| `headless_subagents.jsonl` | four `Agent` sub-agents dispatched in one turn and not waited for: four `local_agent` task ids, `task_progress` heartbeats, and every notification inside the turn |
| `headless_task_moved.jsonl` | a foreground `Bash` call past its timeout, which the CLI moves to the background rather than killing: `task_started` reads `is_backgrounded: false` and a `task_updated` patch flips it, both before the turn's `result`; the completion is notified after it and delivered in a turn of its own |
| `headless_task_absorbed.jsonl` | a backgrounded `Bash` call that completes while a foreground one runs: its notification lands inside the turn, the running turn takes the completion in, and the stream ends on the one `result` with no delivery turn |
| `headless_wakeup.jsonl` | a `ScheduleWakeup` the model ends its turn on, firing a second turn in the same process: a `command_lifecycle` with `state: started` ahead of that turn's `init`, and one with `state: completed` after its `result`, as the stream's last event |
| `headless_nudge_taskstop.jsonl` | a moved call still running at the model's `result`, then the worker's nudge as a second envelope: the nudge's turn opens on `init`, stops the task with `TaskStop` (a `task_updated` to `status: killed`, then a `stopped` notification) and ends on its own `result`, with no delivery turn after it |
| `headless_nudge_waiting.jsonl` | the same call, the nudge answered with a `result` of exactly `WAITING`; the kept task then completes into a delivery turn |
| `headless_subagents_resumed.jsonl` | two background `Agent` sub-agents, each notified and then resumed through `SendMessage` — one addressed by its agentId, one by its name — the model ending a turn while each resumed agent runs: the resume emits `task_started` again for the same id under the `SendMessage`'s `tool_use_id`, ahead of that call's tool result, whose `tool_use_result` carries `resumedAgentId`; the resumed run's notification carries the same `tool_use_id` and is delivered in a turn of its own, and the first run's notification is not repeated |
| `headless_message_absorbed.jsonl` | a user message marked as its user's own (`"origin": {"kind": "human"}`), written as a second envelope while the model is inside the first of two sequential `Bash` calls: the running turn takes it in at that call's result, the model acts on it in the turn's one `result`, and stdout carries no line of the message |
| `headless_message_late.jsonl` | the same marked message, written while the model streams a reply with no tool call left in the turn: the turn ends on its `result`, a turn of the message's own opens on `init` at once, and that turn's `result` acts on it |
| `transcript_headless.jsonl` | the transcript that successful turn wrote |
| `transcript_interactive.jsonl` | an interactive session's transcript after one turn |
| `transcript_message_absorbed.jsonl` | the transcript the absorbed-message run wrote: the message enqueued, taken in as a `queued_command` attachment carrying `origin` `{"kind": "human"}` and `humanTurn: true`, and removed from the queue with reason `absorbed_mid_turn` |
| `status_interactive.json` | the `~/.claude/sessions/<pid>.json` of an idle interactive session, copied while it was alive |
| `hook_session_start_startup.json`, `hook_session_start_resume.json`, `hook_user_prompt_submit.json`, `hook_stop.json` | the stdin body of each hook event the worker registers in managed settings |
| `hook_pre_tool_use_write.json`, `hook_pre_tool_use_edit.json`, `hook_pre_tool_use_notebook_edit.json` | the stdin body of the `PreToolUse` hook a sandboxed turn registers, for a `Write`, an `Edit` and a `NotebookEdit` call — the last naming its target in `tool_input.notebook_path`. `MultiEdit`, in the same matcher, is no tool of the captured binary and has no capture |

## What `capture.sh` does

With no argument a run takes every scenario and produces all twenty-four, into a throwaway `HOME`
under the fixed capture root `/tmp/claude-shim-capture`. Fixed rather than overridable because the
captures embed it — `cwd`, `transcript_path`, the transcript's project directory — so a re-capture
diffs only where the binary's output actually changed. The script owns that tree and wipes it on
start. `capture.sh <scenario>...` takes only the named scenarios — the names are the script's
`SCENARIOS` list — and leaves every other golden and its `provenance.json` entry as committed; a
selection that leaves out a golden with no committed entry fails the run.

The throwaway home holds a copy of the operator's `.credentials.json`, a `settings.json` carrying
`skipDangerousModePermissionPrompt`, `syncClaudeAiSkills: false` and
`disableClaudeAiConnectors: true`, and a `.claude.json` answering onboarding. Without the prompt
skip and the onboarding answer the interactive launch parks on a first-run wizard and never writes a
status file. The skill sync is off because a stream's `system`/`commands_changed` records would
otherwise list the account's claude.ai skills, which the scrub's redaction check refuses. The
connectors are off because every session would otherwise list the account's claude.ai connectors —
their `mcp__claude_ai_…` tools in an `init` record's `tools[]` and in a `deferred_tools_delta`
attachment, their `claude.ai …` display names in `mcp_servers[]` and in that attachment's pending
and failed lists — which the verification refuses ([below](#the-redaction)).

- **The headless captures** are driven with `buildArgv`'s list verbatim — the script's
  `HEADLESS_ARGV`, `--include-partial-messages` among it, plus the cross-session refusal payload it
  passes as `--settings` — and the worker's own one-line user envelope on stdin. A capture taken
  before the worker passed that flag holds no `stream_event` line; its `provenance.json` `argv` says
  which list it was taken with. `runClaude` feeds that envelope from a file, so stdin reaches EOF at
  once — and at EOF the CLI kills a task still running and notifies it `stopped` with no delivery
  turn. The moved, absorbed, wakeup, nudge, resumed sub-agent and message captures need what the CLI
  does with stdin held open, as the engine holds it, so they go through `driveClaude` instead: its
  `drive.py` writes the envelope and closes stdin only once the run settles — at least the results
  the scenario needs, no task still running, and 20 s with no line. In `nudge` mode it also writes
  the worker's nudge as a second envelope, once a result has left tasks running and 10 s have passed
  with no line, naming each task by its `task_started` `task_id` and `description`. The engine waits
  60 s; the stream carries no timestamps, so the longer wait would record nothing different. In
  `absorb` and `late` mode it writes a second envelope too, a message marked as the user's own as
  the engine marks one the turn takes in
  ([../sessions/headless-engine.md](../sessions/headless-engine.md#an-opted-in-message-joins-the-turn-in-flight-d306)):
  3 s into the model's first main-thread tool call (`absorb`), or 1.5 s into the first reply text it
  streams (`late`). Each envelope's stream position — the number of lines read before it was written
  — lands in `<name>.writes`, which the shape check reads. The goldens do not record it, so the
  engine tests that replay the message captures hold the positions as constants of their own. The
  absorbed run's transcript is kept beside its stream, as the one record of how the binary took the
  message in; the late run's is read by the check and not kept. Every envelope a run wrote lands in
  `provenance.json`'s `stdin`, and a driven run that never settles fails the capture. A scenario
  that needs a variable in the binary's environment writes it to `$RAW/<name>.env` first;
  `driveClaude` adds those lines to the launch and `provenance.json` records them as the entry's
  `env`. The resumed sub-agent capture is the one that does, with
  `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`: the binary offers the `Agent` tool's `name` parameter
  only with agent teams enabled, and the refusal payload denies `ListAgents`, so without it an
  agentId is the only address a sub-agent has.
- **The hook bodies** come from a hook of the script's own, registered through `--settings`, which
  fires *beside* the managed registrations rather than replacing them — the same additive merge the
  shim itself implements — so one run yields all three events' stdin. The `PreToolUse` captures come
  from a turn whose `--settings` value has the shape a sandboxed turn's carries — the cross-session
  refusal plus a `PreToolUse` group on the file tools — with a capture hook in place of
  `kc sandbox-hook` that lets every call through; the turn is told to write, edit, and edit a seeded
  notebook, and a tool whose hook never fired fails the capture.
- **The interactive artefacts** come from a session on a private tmux server: the status file is
  copied while the session idles, because the binary removes it at exit, and the transcript once the
  answer and its `aiTitle` record have both landed.

Every nested launch runs with the `CLAUDECODE` / `CLAUDE_CODE_CHILD_SESSION` nesting markers stripped
from the child environment; with them set the binary refuses or misreports the session. It runs
without `KUBECODER_SESSION_NAME` too: that variable is what makes the managed SessionStart hook POST
to a worker daemon, and with it set the hook re-points the calling session's registry entry at the
capture's transcript.

The script **needs a dev container** — the Go toolchain sidecar has no `claude` — so it is never a
gate step. It is self-verifying instead, and writes nothing unless every file passes: it fails if a
golden does not parse, if a value of a shape the scrub maps or any of the content it redacts
survived the scrub, if a task capture's stream no longer brackets its `result` the way the scenario
that takes it exists to record, or if a message capture no longer shows what it exists to show — the
message written during a tool call and answered in the turn's one `result`, or written after the
turn's last tool result and answered by a turn of its own after `init`, the reply carrying what the
message asked for, and the transcript recording it taken in as its user's own. A run the model
answered differently would otherwise land a hollow golden and report success. `goldens_test.go`
holds the committed bytes to that last one too, and `goldens_redaction_test.go` to the redaction.
The script rewrites `provenance.json` on every run, with a fresh entry for each capture it took and
the committed one for every other.

## When a re-capture is owed

Nothing in this repo pins the binary the captures came from: an environment's `claude` arrives in the
local-home image, so the goldens go stale silently whenever the binary that image carries moves.
What ties an upstream bump to re-capturing them is a **standing chore on the issue tracker**,
deliberately not a gate: the capture needs a logged-in credential as well as the dev container
above, and upstream moves often enough that a check on it would sit red. Re-capturing is cheap —
re-run `capture.sh`, read the diff, commit what the binary now emits — and each capture's own
`claudeVersion` in `provenance.json` says which binary it answers for.

## The scrub

The scrub is **textual, over the raw bytes**, with one identifier map per capture group. Ids that
cross files inside a group stay referentially intact — a transcript's `parentUuid` chain, the session
id a stream shares with the transcript it wrote — and groups are independent, so two goldens from
different runs are two sessions. Nothing is trimmed or renamed beyond the redaction below: fields
and whole events no worker parser reads stay in.

| Shape | Synthetic value |
| --- | --- |
| uuid | `00000000-0000-4000-8000-<group><10 digits>`, `<group>` being `01` success, `02` error, `03` task, `04` hooks, `05` interactive, `06` mid-turn task, `07` sub-agents, `08` moved task, `09` absorbed completion, `10` wakeup, `11` nudge answered with `TaskStop`, `12` nudge answered `WAITING`, `13` resumed sub-agents, `14` `PreToolUse` hooks, `15` absorbed message, `16` late message |
| `msg_` / `req_` / `toolu_` ids | the prefix plus 24 digits |
| task id | `t` plus 8 digits |
| the claude.ai bridge session, in both its shapes (`cse_…`, `/code/session_…`) | 24 digits |
| `pid` | `424242` |
| the messaging socket | `/tmp/cc-socks/424242.sock` |
| `procStart` | `10000000` |
| `pidDomain` | `linux:0…0:pid:[4026531836]` |
| `tmux` | `claude-shim-capture:@0.%0` |
| the capture machine's home, in a path no `HOME` override reached | the capture home, `/tmp/claude-shim-capture/home` |

Because it maps by shape and by a small set of keys, a live value in a shape it does not map survives
it, and the script's own verification pass can only re-check the shapes the map covers. An assistant
`thinking` block's `signature` is one such: an opaque blob the scrub never touches, carried through
into the goldens as captured. A `SendMessage` resume result's `message` is another: it names the
resumed agent by a seven-character prefix of its live id, which no worker parser reads.

### The redaction

The captures come off a real machine and a real account, and three surfaces carry that machine's or
that account's content rather than the binary's. The scrub blanks them — the one rule that changes
what a record says:

- **the whole-payload attachments** a transcript carries: `prompt_snapshot`, a verbatim snapshot of
  the system prompt and the tool schemas around it; `session_context`, the account's own details;
  and `instructions`, the instruction files the machine's managed policy contributes, its
  `/etc/claude-code/CLAUDE.md` verbatim among them. Every value in the attachment is blanked to its
  type's zero — `""`, `0`, `false` — its keys, each `type` that holds a string (what a record or
  block is) and the record around it kept, and the record's own `rendered` array goes with it: it
  repeats the same payload as the prose the session read. A `type` holding anything else — a tool
  schema's property named `type` holds an object — is payload, blanked like the rest;
- **the request snapshot** a transcript records beside them: an `api-request-shape` record's `shape`
  (the system prompt and the tool schemas) and an `api-request-blob` record's `message` (the
  messages sent, which repeat the managed instructions and the account's details as the reminders
  the session read), each blanked to its zeros the same way, the record kept;
- **the capture machine's home**, in the two paths no `HOME` override reaches: `provenance.json`'s
  `claudeBinary`, and the absolute command of a hook the machine's managed settings registered, which
  the `system`/`stop_hook_summary` record names. The synthetic is the capture home rather than a
  placeholder because the replayer rewrites that prefix into the environment's own home
  ([templating.md](templating.md)) — a redacted path replays inside the environment instead of naming
  the machine the capture came from.

**Payloads are blanked in place; no record is dropped.** `headless_subagents.jsonl`'s tool-listing
`init` record is the one the sub-agent ordering assertion needs inside the turn, and a set that keeps
every record it captured stays honest about what the binary emits. Nothing a worker parser reads
changes shape or value, and a blanked record is the only one re-serialised — every other line keeps
the bytes it was captured with.

**What the scrub leaves in fails the run.** A capture lists no connector, so neither the
`mcp__claude_ai_` nor the `claude.ai ` prefix may occur in a golden at all, whatever follows it: a
connector the setting failed to keep out, or one named only inside a sentence, stops the capture
instead of shipping. A blanked payload must hold nothing but zeros. Either failure stops the run
before it writes a single file.

Ten of the committed goldens — every `headless_*.jsonl` but `headless_success.jsonl`,
`headless_error.jsonl` and the two message captures, and `transcript_interactive.jsonl` — were taken
with the account's connectors on, and carry their inventory under synthetic names: `claude.ai
connector <NN>` for a connector's display name and `mcp__claude_ai_connector_<NN>__tool_<NNNN>` for
each tool name it contributes, as `provenance.json`'s `syntheticValues.connector` records.
`goldens_redaction_test.go` checks the committed bytes again, apart from the script: a connector
prefix there may continue only as one of those synthetic names, and a blanked payload may hold
nothing but zeros, each `type` holding a string aside.

## What the captures turned out to hold

Taken as captured, not corrected:

- the error `result` is `subtype: "success"` with `is_error: true` — the subtype does not carry the
  failure;
- `task_notification` carries `usage` for a `local_agent` task and none for a `local_bash` one —
  four of `headless_subagents.jsonl`'s eight have it, and none of the Bash-task captures do;
- every headless stream opens with a `hook_started` / `hook_response` pair *before* `init`, because
  the capture container had a managed hook registered;
- `thinking_tokens` has no worker reader, as the transcripts' bookkeeping records do not;
  `background_tasks_changed` is read for its subtype alone, which the raw file keeps inside the
  nudge's turn as a task notice; and of `task_updated`'s fields the turn tracker reads
  `patch.is_backgrounded` and nothing else. All three are replayed unchanged;
- partial messages are the main thread's: none of `headless_subagents.jsonl`'s hundred
  `stream_event` lines carries a `parent_tool_use_id` — a sub-agent's own lines there are whole
  `assistant` and `user` events alone — and a turn that calls no model, `headless_error.jsonl`'s,
  prints none;
- a sub-agent's own tool calls surface in the **parent** stream: the four `local_agent` tasks and the
  four `local_bash` tasks they started are eight `task_started` ids in one turn, and every one of
  them is notified there too — the four `Agent` tasks marked `is_backgrounded`, the four the
  sub-agents started marked `owned_by_subagent`, which is the split the turn rule reads;
- `task_progress` arrives while a sub-agent works, so a turn with sub-agents in flight is never
  silent;
- a user message written into the open stdin leaves no line on stdout, whether the running turn
  takes it in or a turn of its own answers it — only the transcript shows which;
- the CLI delivers queued completions one follow-up turn at a time, and a turn's own `result` can be
  followed by four more — but `system`/`init` does not mark those boundaries: in
  `headless_subagents.jsonl` one lands mid-turn on line 110, and the results on lines 153 and 154 are
  adjacent with none between.
