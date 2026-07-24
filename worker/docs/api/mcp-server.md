# The loopback MCP server

A third listener, bound to `127.0.0.1:44557` only, serves an MCP server over Streamable HTTP for the
in-pod Claude to call (D074). Like the localhost session sub-path, the loopback bind excludes
**off-pod** callers — it carries no bearer token and is unreachable on the pod IP — while deliberately
trusting every co-pod container (the [pod-internal trust model](../../../docs/platform/pod-internal-trust.md)).

## Why Streamable HTTP, why loopback

The in-pod Claude is the MCP client and can't tune an SSE transport, so Streamable HTTP is the
workable in-pod transport. The server is registered into `~/.claude.json` automatically at setup (see
[../setup/claude-launch.md](../setup/claude-launch.md)) so a freshly launched Claude discovers it with
no operator action; the registration URL (`MCPURL`) is byte-identical per pod, keeping the merge
idempotent on the shared home.

## The two tools

`NewServer` (`internal/mcp`) registers exactly the tools parsed from the tool-definition bytes
imported from the contracts package — their names, descriptions, and input schemas are served
**verbatim** from those defs (a def with no matching handler is a build error):

- **`notification`** — forwards an agent notification.
- **`clear`** — clears the calling session; it reads which session is calling from the per-request
  `X-Kubecoder-Session-Name` header (`HeaderSessionName` — the same constant the `~/.claude.json`
  registration writes, so a rename can't silently break it), which Claude expands from
  `${KUBECODER_SESSION_NAME}` at connect time.

A tool call performs **no local action and decides nothing** — it forwards onto the notification hub
(see [notifications.md](notifications.md)) for the controller to act on, keeping the worker a pure
server (D002).

The tool **result is honest about delivery**. After validating its arguments, each tool reads whether
a controller subscriber is connected (the **notify** hub's `SubscriberCount() > 0` at emit time — a
non-atomic read, D103; the open-session channel shares the non-atomicity but **not** the rule, since
it counts only subscribers that would accept the signal, see
[localhost-subpath.md](localhost-subpath.md#deliverability-is-routing-aware-d143)), always attempts the best-effort
forward, then returns **success** when a subscriber was connected and a **tool error** ("not
delivered … retry") when none was — so a forward dropped into an empty hub (the controller-reconnect
window) surfaces to the agent as a retryable failure instead of a false success. The full-channel
drop (a live subscriber whose buffer is full) is **not** detected, and the tool **schema is
unchanged** — only the undelivered-path result text/`IsError` differs. Validation errors
(missing/empty message; no resolvable calling session) still short-circuit before this step and
forward nothing.
