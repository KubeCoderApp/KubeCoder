# The loopback MCP server

A third listener, bound to `127.0.0.1:44557` only, serves an MCP server over Streamable HTTP for the
in-pod Claude to call (D074). Like the localhost session sub-path, the loopback bind excludes
**off-pod** callers — it carries no bearer token and is unreachable on the pod IP — while deliberately
trusting every co-pod container
([pod-internal trust model](../../../docs/platform/pod-internal-trust.md)).

The MCP handler is the http server's **root handler**; there is no mux on that port, so the server
answers on any path. The `/mcp` path is a registration convention only — it exists to build the URL
written into `~/.claude.json` and appears in one log line. The listener is built on a cancellable base
context, because cancelling it is the only thing that ends a connected client's standing GET when the
worker shuts down ([../startup-and-lifecycle.md](../startup-and-lifecycle.md)).

## Why Streamable HTTP, why loopback

The in-pod Claude is the MCP client and cannot tune an SSE transport, so Streamable HTTP is the
workable in-pod transport. The server is registered into `~/.claude.json` automatically at setup (see
[../setup/claude-launch.md](../setup/claude-launch.md)) so a freshly launched Claude discovers it with
no operator action, and the registration URL is byte-identical per pod, keeping the merge idempotent
on the shared home.

A malformed or unhandled tool definition is a **startup** failure: the handler is built before any
listener binds, so the process exits rather than serving a broken toolset.

## The two tools

Names, descriptions and input schemas are served **verbatim** from the tool-definition artifact
embedded in the generated contracts package ([../contracts.md](../contracts.md)) — no consumer
re-lists them, and a definition with no matching handler fails startup.

- **`notification`** — takes a required `message` string and forwards an agent notification.
- **`clear`** — takes **no arguments**; it clears the calling session, reading which session is calling
  from the per-request `X-Kubecoder-Session-Name` header. That header name is the same constant the
  `~/.claude.json` registration writes, so a rename cannot silently break it, and Claude expands its
  value from `${KUBECODER_SESSION_NAME}` at connect time. A blank or absent header is a tool error and
  forwards nothing.

The SDK's low-level registration path performs **no argument validation against the served schema**,
which is why the `notification` handler validates by hand: an empty or missing message is a tool error
and forwards nothing.

A tool call performs **no local action and decides nothing** — it forwards onto the notification hub
([notifications.md](notifications.md)) for the controller to act on, keeping the worker a pure server
(D002).

## Honest delivery

The tool **result is honest about delivery**. After validating its arguments, each handler forwards
best-effort onto the hub and answers from **the fan-out's own count**: `Forward` reports how many
subscribers enqueued the value, and the handler returns **success** when that count is non-zero, a
**tool error** when it is zero. Each tool words its own — *the notification was not delivered to the
operator; retry*, *the clear was not carried out; retry* — naming what did not happen rather than
the subscriber machinery that did not take it, since the reader is a language model with no way to
act on the bus. Both of the hub's drop routes therefore reach the agent as a retryable failure
rather than a false success — no subscriber connected at all, and a live subscriber whose buffer is
full. A mixed fan-out, one subscriber taking it while another is full, is a success: the value
reached someone.

Answering from the count is also what keeps the report **atomic** with the forward. There is no
separate subscriber read to go stale in between, so a subscriber that leaves mid-call cannot produce
a false success either.

The tool schema is unchanged: only the undelivered path's result text and error flag differ. Results
are tool-level errors, never protocol errors.

The open-session channel answers a **different question, differently**: it reads deliverability in a
separate, non-atomic read *before* forwarding, and counts only the subscribers that would accept the
signal (see [localhost-subpath.md](localhost-subpath.md#deliverability-is-routing-aware-d143)).
