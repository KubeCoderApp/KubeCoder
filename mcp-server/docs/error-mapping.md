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
a caller can branch on `name-conflict`, `session-busy` or `restart-required` without parsing prose.
The `detail` is appended only when present.

## What is not an error

- **A command that ran and failed.** The project verbs return `ProjectCommandResult` with
  `ok=false` and a nonzero exit code as a **normal** result. A failing test suite is the answer to
  the question that was asked; only an infrastructure failure — env not running, unknown verb,
  controller unreachable — is a tool error.
- **Deleting an environment that is already gone.** The 404 is swallowed in the client and the tool
  returns no environment.
- **A long-poll that times out.** `get_session_response` returns `state: running` so the caller
  re-polls; the turn is still alive.

## Tools raise directly too

`call_controller` handles refusals that came from ①. A tool also raises `ToolError` itself when it
can refuse *before* making a call, which keeps a doomed request off the wire and lets the message
name the fix:

- `project` and `cwd` both given, or a `project` that matches no component, or one whose name is
  ambiguous across the env's repos.
- A drive tool aimed at an interactive session.

Both live in `tools/session.py` — see [session tools](session-tools.md).
