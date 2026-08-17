# Notifications — the SSE stream + hub

The worker exposes a long-lived **server→client** SSE stream the controller subscribes to, and an
in-process hub that feeds it (D074). This is the one channel where data flows controller-ward, and it
preserves the "worker never dials out" rule (D002) because the **controller** is the client that dials
and holds the stream open; the worker only answers.

## The endpoint

`GET /notifications`, a route on the control-port mux, bearer-protected like the rest of surface ③ —
not a new port, not the localhost listener. The controller opens it once per running env.

Frames are bare `data: <json>` — **no `event:` names on this stream**, unlike the headless response
stream ([surface-3.md](surface-3.md)), which names its events. A `: keepalive` comment goes out every
20 seconds to hold the connection open. The handler exits on client disconnect, on the shutdown
broadcast, or on a write error, and always unsubscribes.

## The hub

`notify.Hub` is both the single forwarder and the subscriber registry. Each connected stream gets a
**buffered channel of 8**; `Forward` fans a value out with a **non-blocking** send under the hub
mutex. Delivery is **best-effort with no buffering and no replay**: with no subscriber, or a
subscriber whose buffer is full, the forward is dropped, and a producer is never blocked on a slow or
absent consumer. The hub decides nothing — a producer forwards, the controller acts.

`Forward` returns **how many subscribers enqueued the value**, which is the only deliverability
answer the hub gives: a zero return means the value reached nobody, whichever way it was dropped.
`SubscriberCount` is an observability read for the SSE connect log — a connected subscriber is no
proof its buffer had room — so nothing decides delivery from it. The MCP tool producers answer their
caller from that count, which is what makes a dropped forward **honest** rather than silent
([mcp-server.md](mcp-server.md)).

The hub also carries a **shutdown broadcast**, guarded so it fires once. On graceful teardown
([../startup-and-lifecycle.md](../startup-and-lifecycle.md)) it closes and the parked SSE handler ends
promptly, because a plain `Shutdown` does not cancel an in-flight handler's request context.

## What flows over it

**`status-changed` pokes** — a payload-less forward that is the freshness signal for the **whole**
`GET /status` document (D097/D126). It is never the data source: it says "re-read `/status`", and the
controller re-pulls the live document and reconciles. The poke **discards `Forward`'s return**: it has
no caller to answer to, and a dropped one self-heals, because the controller pulls `/status` as soon
as the stream establishes (D126).

It is **fired from inside the producers' state-writers** (D126), so a `/status`-visible change and its
signal are one operation and cannot drift apart. Four producers, seven sites:

- the **session registry writer** — the single write funnel, firing only after a successful persist,
  under the manager lock;
- the **tunnel status setters** — both of them, the direct set and the identity-gated one that the
  asynchronous stdout reader uses;
- the **advisory setup-status holder's** replace, under its own mutex, after the store;
- the **gating setup state machine's** three writers — the per-step status write, the failure, and the
  completion that flips the phase to `ready`.

The two setup producers are different types with confusingly similar names: the *advisory* holder
([../setup/advisory.md](../setup/advisory.md)) gates nothing, while the gating machine
([../setup/state-machine.md](../setup/state-machine.md)) owns the `phase` field and `/readyz`. The
machine's failure writer records the step and flips the phase to `error` in one locked section, so
that pair is one poke rather than two.

The fire always happens **after** the new state is observable through `/status`.

That list is not the full set of `/status` contributors. The claude-code block's session state is a
live tmux liveness probe with no state-writer to fire from; its freshness comes instead from the
reaper, which samples tracked tmux sessions every few seconds and persists a death through the
registry writer above. Session-state freshness is therefore **sampled, not instantaneous**: a
`/status` read is live, but the poke that follows a tmux death waits for the reaper's next tick, so
~3s — roughly one tick — is the system-level freshness floor for session state.

**No transition allowlist.** Firing from a writer unconditionally means the registry's boot-restore
and its SIGTERM running→was-running flip fire too. Both are harmless: boot-restore runs before any
controller subscriber connects, so the best-effort hub drops it, and the SIGTERM flip changes only
the registry's internal status field, which `/status` does not surface, so the controller's
change-gate suppresses the no-op re-render.

The **headless engine fires nothing** — headless state is not part of `WorkerStatus`. The consequence
is worth knowing: the surface-③ session list can change with no poke behind it.

**Agent notifications and clears** — forwarded by the MCP tool handlers
([mcp-server.md](mcp-server.md)) for the controller to turn into a Telegram notification or a session
clear.

## The other three SSE channels

This is not the worker's only stream, and the four are deliberately distinct:

- the **open-session channel** on the localhost listener, over a separately-typed hub so a
  cross-delivery cannot compile ([localhost-subpath.md](localhost-subpath.md));
- the **advisory setup-progress channel**, also on the localhost listener and also over a hub of its
  own type — a level rather than a stream of events
  ([setup-progress-channel.md](setup-progress-channel.md));
- the **headless response stream**, which is per-session and does use named events
  ([surface-3.md](surface-3.md)).
