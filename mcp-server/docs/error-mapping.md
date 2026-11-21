# What the caller sees when something fails

The client is a language model, and it distinguishes poorly between "the tool refused me" and "the
tool is broken". So every failure the adapter can attribute is delivered as a **tool error** — an
`isError` result carrying prose — rather than as a transport or protocol fault. The in-pod worker
MCP server makes the same choice for the same reason.

## One wrapper, one mapping

Every tool body wraps its ① call in `call_controller(...)` (`tools/errors.py`). It awaits the
coroutine and converts a [`ControllerError`](controller-client.md) into a FastMCP `ToolError`, which
the framework renders as an `isError` result. That is the single place the mapping happens.

The message is built from the `Problem`:

```
controller rejected the request [<type>, status <status>]: <title> — <detail>
```

The `type` slug is included deliberately. It is the stable, documented half of the problem body, so
a caller can branch on `name-conflict`, `session-busy` or `validation-error` without parsing prose.
The `detail` is appended only when present.

## Hints: the next step, where the caller meets the error

A family whose callers have something to do about a slug passes `call_controller` its **hints**: a
static next step per `type`, appended to the message on a line of its own. The session drive tools
are the one family that does (`tools/session.py`'s `DRIVE_HINTS`), for the three refusals a driver
meets when the environment under its session restarts:

- **`worker-unreachable`** — the pod is away; call again.
- **`conflict`** — the environment is not running: wait for it with `get_environment` and
  `wait: settled`, report an `error` or `stopped` answer instead of retrying, and otherwise carry
  the conversation on with `start_headless_session(resume=<conversation_id>)` and send it
  `"continue"`.
- **`session-busy`** — the session is mid-turn and the environment is fine: collect the turn with
  `get_session_response` before sending again. It goes on to say what the refusal means for each
  send: one without `mid_turn` is refused while any turn is in flight, and `mid_turn: true` adds the
  message to the running turn instead, refused only while that turn is ending or being interrupted.
  The send is the one drive tool this slug comes from, so the hint names its argument.

Hints are keyed per family because a slug means different things on different routes: `conflict` is
the shared gate's environment-not-running on the session routes and a hash mismatch on a file
write. The recipe is in the error text rather than in the per-env preamble because a session reads
an error only when it meets one, while every session with fleet access pays for the preamble
([fleet-admin.md](../../docs/platform/fleet-admin.md)).

## What is not an error

- **A command that ran and failed.** The project verbs return `ProjectCommandResult` with
  `ok=false` and a nonzero exit code as a **normal** result, a `build`, `test` or `lint` in which
  nothing ran (`nothingRan=true`, exit code 3) included. A failing test suite is the answer to
  the question that was asked; only an infrastructure failure — env not running, unknown verb,
  controller unreachable — is a tool error.
- **Deleting an environment that is already gone.** The 404 is swallowed in the client and the tool
  returns `{}`, the same plain OK as a delete that did the work. A timer's delete swallows nothing:
  `delete_timer` on an unknown id is a `not-found` tool error, so a mistyped id never reads as done.
- **A long-poll that times out.** `get_session_response` returns `state: running` so the caller
  re-polls; the turn is still alive.

## Tools raise directly too

`call_controller` handles refusals that came from ①. A tool also raises `ToolError` itself when it
can refuse *before* making a call, which keeps a doomed request off the wire and lets the message
name the fix:

- `project` and `cwd` both given, or a `project` that matches no component, or one whose name is
  ambiguous across the env's repos.
- A drive tool aimed at an interactive session.
- A handle that no longer names the conversation the caller asserted
  ([session-conversation.md](session-conversation.md)).
- An `env_vars` token on the headless start that is not `NAME=VALUE`, or whose NAME is under the
  reserved `KUBECODER_` prefix; the message names the offending token and the rule it broke.
- `read_file`'s `tail_lines` together with `start_line` or `end_line`.

The first four live in `tools/session.py` — see [session tools](session-tools.md); the last in
`tools/file.py`. `read_file`'s other refusals come after its ① read, because only the bytes can
tell, in this order: a file that is not UTF-8 text, or holds a NUL byte, is
`adapter refused the request [not-text]: …` on every kind of read, its message naming the ① route
that serves the raw bytes; then a read naming no range of a file over 128 KB is `[file-too-large]`,
its message giving the file's bytes and lines and naming `start_line`/`end_line` and `tail_lines`.
A range or a tail is never refused for its size below ①'s own 16 MiB cap, whose `file-too-large`
passes through `call_controller` like any ① refusal. `create_timer` also
refuses before calling, though not with a `ToolError` of its own: an `at` with no UTC offset fails
the contracts `CreateTimerRequest`'s own validation as the tool builds the body. Every other timer
rule is ①'s, and reaches the caller through `call_controller`. The conversation
mismatch carries a slug of its own in the same bracketed position the ① message uses,
`adapter refused the request [conversation-mismatch]: …`, so a caller can branch on it exactly as it
branches on a ① `type`; the wording says `adapter` rather than `controller` because nothing was
sent.
