# The loopback MCP server

A third listener, bound to `127.0.0.1:44557` only, serves an MCP server over Streamable HTTP for the
in-pod Claude to call (D074). Like the localhost sub-path, the loopback bind excludes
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
no operator action, and the registration is byte-identical per pod, keeping the merge idempotent
on the shared home.

That discovery is the `~/.claude.json` registration and nothing else, which is why
**`--strict-mcp-config` takes it away** — the flag is "only use MCP servers from `--mcp-config`,
ignoring all other MCP configurations" (`claude --help`), and the registration is one of those
others. So a headless session created with `strictMcpConfig`
([../sessions/headless-engine.md](../sessions/headless-engine.md)) and no `mcpConfig` entry naming
this server runs with **none** of these tools at all. Nothing in the worker compensates: it
serves the listener either way, and only the spawned `claude` decides whether to connect.

In a `fleetAdmin` environment the same flag costs a second server. The north adapter's registration
reaches a session through `--mcp-config` rather than through `~/.claude.json`, so strict does not
ignore it — the engine drops it deliberately instead, on the same reasoning
([../../../docs/platform/fleet-admin.md](../../../docs/platform/fleet-admin.md)).
`disableFleetAdmin` drops that registration alone and leaves this server's: it is the second way a
session gives up the fleet tools, and it strips the adapter's credential from `claude`'s environment
as well ([../sessions/headless-engine.md](../sessions/headless-engine.md)). The two servers are
otherwise independent: a granted session carries both, under distinct keys
(`kubecoder-worker` here, `kubecoder-fleet` there).

A malformed or unhandled tool definition is a **startup** failure: the handler is built before any
listener binds, so the process exits rather than serving a broken toolset.

## The two tools

Names, descriptions and input schemas are served **verbatim** from the tool-definition artifact
embedded in the generated contracts package ([../contracts.md](../contracts.md)) — no consumer
re-lists them, and a definition with no matching handler fails startup. The served set is therefore
whatever the contracts define, never a worker-side list.

- **`notification`** — takes a required `message` string and forwards an agent notification onto the
  notification hub ([notifications.md](notifications.md)) for the controller to act on. It performs
  **no local action and decides nothing** — the forward is all it does, and the controller is what
  acts on it, which is what keeps the worker a pure server (D002).
- **`queue_resume_nudge`** — takes **no argument** and queues a resume nudge for the **calling**
  session, ahead of a restart that session expects to cause
  ([../sessions/restore-nudge.md](../sessions/restore-nudge.md)). Unlike `notification` it **acts in
  the pod** and forwards nothing: it sets the flag on the caller's own registry row, and the manager
  persists that row before the call returns — the caller is about to trigger the restart it is
  asking to be woken after, so a request still only in memory would be worth nothing.

The SDK's low-level registration path performs **no argument validation against the served schema**,
which is why the `notification` handler validates by hand: an empty or missing message is a tool error
and forwards nothing. `queue_resume_nudge`'s served schema is an empty object and its handler reads
no arguments at all, so it has nothing to validate.

## Which session is calling

**A tool call carries its caller's identity in one HTTP header, `X-Kubecoder-Session-Name` (D251),
and a call whose caller cannot be resolved is refused rather than defaulted to a session.** The
`~/.claude.json` registration writes it with the value `${KUBECODER_SESSION_NAME:-}` — a shell
expansion Claude resolves from its own environment, into which the launch command exports that
variable for every tmux session ([../setup/claude-launch.md](../setup/claude-launch.md)).
`mcp.HeaderSessionName` is the single constant the registration writes the key from and the handlers
read it back under, so the two cannot drift apart and a rename cannot silently turn every identified
call into a refusal.

`callingSessionName` reads the header **per request** — the one on the tool call it is serving,
never one captured when the MCP session opened — and answers `""`, meaning *no identifiable
session*, when it is absent, empty, whitespace-only, or still carrying the unexpanded `${` literal.
A headless session and a `claude` started by hand in a plain pod shell both reach that answer by
design: neither has the variable set, and neither is a session the boot restore resumes.

`notification` does not depend on the header. `queue_resume_nudge` does, and refuses both ways it
can come up empty — no identifiable caller, and a caller whose name is not a tracked tmux session —
each as a tool-level error over an untouched registry. An untracked name is refused rather than
turned into a fresh row: the only sessions the boot restore resumes are rows the registry already
holds, so a row invented here would be a session nothing ever launched.

## `notification` is honest about delivery

The tool **result is honest about delivery**. After validating its arguments, the handler forwards
best-effort onto the hub and answers from **the fan-out's own count**: `Forward` reports how many
subscribers enqueued the value, and the handler returns **success** when that count is non-zero, a
**tool error** when it is zero. The wording names what did not happen — *the notification was not
delivered to the operator; retry* — rather than the subscriber machinery that did not take it, since
the reader is a language model with no way to act on the bus. Both of the hub's drop routes therefore
reach the agent as a retryable failure
rather than a false success — no subscriber connected at all, and a live subscriber whose buffer is
full. A mixed fan-out, one subscriber taking it while another is full, is a success: the value
reached someone.

Answering from the count is also what keeps the report **atomic** with the forward. There is no
separate subscriber read to go stale in between, so a subscriber that leaves mid-call cannot produce
a false success either.

A refusal is a **tool-level** error, never a protocol error, so Claude reads it as the tool's own
rejection.

The open-session channel answers a **different question, differently**: it reads deliverability in a
separate, non-atomic read *before* forwarding, and counts only the subscribers that would accept the
signal (see [localhost-subpath.md](localhost-subpath.md#deliverability-is-routing-aware-d143)).
