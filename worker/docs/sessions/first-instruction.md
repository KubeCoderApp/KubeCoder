# The create's first instruction (D257)

A session create may carry the first thing that session is to work on. Surface ③'s
`POST /sessions` takes an optional `initialPrompt` ([../api/surface-3.md](../api/surface-3.md)), and
it rides `Manager.Start` → `spawnAndRecord` → `SpawnSession` → `BuildClaudeCommand`, which appends it
as the launched `claude`'s **positional prompt** — the argument Claude submits as a user turn rather
than leaving in the composer ([../setup/claude-launch.md](../setup/claude-launch.md)).

So there is no readiness race to lose: the instruction is an argument to the process, not text typed
into a pane after it comes up, and the session is already working on it by the time the optimistic
create answers. An empty string is no instruction, on the same forgiving terms an empty `cwd` gets,
so no caller upstream has to normalise one away.

## Seeded once, never replayed

The instruction is consumed by the spawn and recorded **nowhere**. `spawnAndRecord` hands it to the
launcher and then writes the registry row without it, so the next boot restore relaunches that
session bare — as do a resume and the resume→fresh fallback. Nothing in the registry could replay it,
because nothing in the registry holds it.

`LaunchSession`, the restore/resume primitive, takes no prompt parameter at all: "never replayed" is
structural rather than a call-site convention, the same shape the
[restore nudge](restore-nudge.md) uses from the other side. The two cannot collide either — in
`BuildClaudeCommand` the seed is the resume branch's `else`, so one argv carries a nudge or a seed
and never both.

It is therefore a seed, not a channel: nothing here sends a message to a session already running.

## Surface ③ alone seeds

The worker-local localhost create carries no such field
([../api/localhost-subpath.md](../api/localhost-subpath.md)) and always launches bare — its caller is
the connect CLI, which lands the operator in the session's own pane. Headless creates carry none
either: a headless client creates and then sends ([headless-engine.md](headless-engine.md)).

The one caller that sends one today is the MCP adapter's `start_session`
([../../../mcp-server/docs/session-tools.md](../../../mcp-server/docs/session-tools.md)), whose
client cannot reach an interactive session any other way.
