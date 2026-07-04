# The loopback MCP server

A third listener, bound to `127.0.0.1:44557` only, serves an MCP server over Streamable HTTP for the
in-pod Claude to call (D074). Like the localhost session sub-path, the **loopback bind is the security
boundary** — it carries no bearer token and is unreachable on the pod IP.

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

## Honest delivery result

Both tools consult the hub's `SubscriberCount()` **at emit time, before forwarding** (the same
non-atomic-read idiom `Manager.emitOpenSignal` already uses, D103): the forward is always attempted
— best-effort delivery is unchanged — but when no `/notifications` subscriber was connected at that
instant (e.g. mid-controller-redeploy/reconnect), the tool returns a tool error (`IsError:true`)
telling the calling agent the forward was **not** delivered and to retry, instead of reporting
success. A successful forward (≥1 subscriber) still returns the unchanged success text
(`"notification forwarded"` / `"clear forwarded"`). Only the tool **result** differs by
deliverability — the tool schemas (name, description, input schema) are unaffected.
