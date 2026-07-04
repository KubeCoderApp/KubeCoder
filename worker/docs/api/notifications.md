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

The hub also carries a **shutdown broadcast**: on the worker's graceful teardown (see
[../startup-and-lifecycle.md](../startup-and-lifecycle.md)) `Shutdown` closes it and the parked
`/notifications` SSE handler ends promptly and unsubscribes — a plain `http.Server.Shutdown` does not
cancel the handler's request context, so the stream needs this in-process drain signal.

Because there is no replay, a forward produced while **no subscriber is connected** is silently
dropped. The MCP tool producers make that outcome **honest** rather than silent: when the hub reports
zero subscribers at emit time the tool still attempts the (best-effort) forward but returns an error
result telling the agent delivery did not happen and to retry (see [mcp-server.md](mcp-server.md)); a
forward with a subscriber present returns success.

## What flows over it

- **`status-changed` pokes** — a payload-less `AgentNotificationForward{Kind: status-changed}` that is
  the freshness signal for the **whole** `GET /status` document (D097/D126). It is payload-less and is
  never the data source: it just says "re-read `/status`," and the controller re-pulls the live
  document (session state + `sessionId`, tunnel state + url, advisory setup) and reconciles + re-renders.
  - **Fired from each producer's sole state-writer** (D126): the session registry write, the tunnel
    status setter, and the setup-status holder's write each raise the signal as part of writing their
    state — so a `/status`-visible change and its signal are one operation and cannot drift apart. This
    covers session create/stop/clear, the late `sessionId` fold, the autonomous reaper removal, every
    tunnel transition (including the asynchronous login-required / active / process-exit ones), and
    every advisory-setup step. The fire happens **after** the new state is observable via `/status`
    (the writer persists/sets, then fires).
  - **No transition allowlist.** Firing from the sole writer means boot-restore and the SIGTERM
    running→was-running flip also fire; both are harmless — boot-restore runs before any controller
    subscriber connects (the best-effort hub drops the fire), and the SIGTERM flip changes only the
    registry's internal status field, which `/status` does not surface, so the controller's change-gate
    suppresses the no-op re-render. The signal is the renamed successor to the setup-only `env-changed`
    poke; the rename names its bond to `GET /status` and disambiguates it from the controller's
    distinct watch-driven `on_env_changed` (k8s object change).
- **Agent notifications and clears** — forwarded by the MCP tool handlers (see
  [mcp-server.md](mcp-server.md)) for the controller to turn into a Telegram notification or a session
  clear.
