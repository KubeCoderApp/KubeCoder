# Notifications — the SSE stream + hub

The worker exposes a long-lived **server→client** SSE stream the controller subscribes to, and an
in-process hub that feeds it (D074). This is the one channel where data flows controller-ward — and it
preserves the "worker never dials out" rule (D002), because the **controller** is the client that
dials and holds the stream open; the worker only answers.

## The endpoint

`GET /notifications` (a route on the control-port mux, bearer-protected like the rest of surface ③ —
not a new port, not the localhost listener) is a long-lived stream with a keepalive cadence
(`server/notify.go`). The controller opens it once per running env and consumes the events.

## The hub

`notify.Hub` (`internal/notify`) is the single forwarder shared between producers (the MCP tool
handlers and the advisory-setup goroutine) and the SSE subscriber registry. `Subscribe`/`Unsubscribe`
register a buffered channel per connected stream; `Forward` fans a value out to every current
subscriber with a **non-blocking** send. Delivery is **best-effort with no buffering or replay**: with
no subscriber (or a full subscriber channel) the forward is dropped, and `Forward` never blocks a
producer on a slow or absent consumer. The hub decides nothing — a producer forwards, the controller
acts.

## What flows over it

- **`env-changed` pokes** — a payload-less `AgentNotificationForward{Kind: env-changed}` emitted on
  **every advisory-setup transition** (D097, see [../setup/advisory.md](../setup/advisory.md)). During
  a stable-pod setup window nothing else drives the controller's reconcile (the k8s watch sees no pod
  event for a status-file write, only the slow periodic resync), so the poke makes per-step re-render
  prompt. It is payload-less so the actual `SetupStatus` keeps flowing on its one channel (the status
  file); the poke just says "re-read."
- **Agent notifications and clears** — forwarded by the MCP tool handlers (see
  [mcp-server.md](mcp-server.md)) for the controller to turn into a Telegram notification or a session
  clear.
