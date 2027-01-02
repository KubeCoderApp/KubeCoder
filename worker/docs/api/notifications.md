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
signal are one operation and cannot drift apart. Nine producers, twenty sites:

- the **session registry writer** — the single write funnel, firing only after a successful persist,
  under the manager lock;
- the **tunnel status setters** — both of them, the direct set and the identity-gated one that the
  asynchronous stdout reader uses;
- the **sshd status setter** — the capability's sole status writer, so every transition of the
  supervised daemon pokes without a call at each site
  ([../capabilities/sshd.md](../capabilities/sshd.md));
- the **editor's status setter** — the web editor's sole status writer, on the same footing
  ([../capabilities/editor.md](../capabilities/editor.md));
- the **https capability's** two — a certificate that was taken, and the held one's end
  ([../capabilities/https.md](../capabilities/https.md));
- the **advisory setup-status holder's** replace, under its own mutex, after the store;
- the **gating setup state machine's** four writers — the per-step status write, a step's end, the
  failure, and the completion that flips the phase to `ready`;
- the **headless engine's** six — `Create`, `Send` and `Interrupt` (each only when it moves the
  session's status: a refused send and an interrupt with no busy turn poke nothing), `End` (a no-op
  `End` for an unknown name pokes nothing), `finishTurn`, and **once per `ReapIdle` sweep that
  actually reaped**, a payload-less poke needing no more than one for a batch. `appendLog` fires
  nothing: a poke per streamed chunk would be a storm
  ([../sessions/headless-engine.md](../sessions/headless-engine.md)).
- the **environment-use monitor's** two — its sample, only when the in-use verdict flips, and an
  sshd login while the environment is out of use. The window heartbeat behind the verdict pokes
  nothing of its own ([../env-use.md](../env-use.md)).

The two setup producers are different types with confusingly similar names: the *advisory* holder
([../setup/advisory.md](../setup/advisory.md)) gates nothing, while the gating machine
([../setup/state-machine.md](../setup/state-machine.md)) owns the `phase` field and `/readyz`. The
machine's failure writer records the step and flips the phase to `error` in one locked section, so
that pair is one poke rather than two.

The fire always happens **after** the new state is observable through `/status`.

**One fire is conditional**: `POST /local/sessions/activity`, the localhost route the interactive
kind's Claude turn-boundary hooks poke
([localhost-subpath.md](localhost-subpath.md#turn-boundary-poke)). Its change originates in Claude
rather than in this process — a turn starting or resolving moves the session's derived `title` and
`lastActivityAt` — and the route folds both onto the registry, so on a boundary that moved something
the registry writer's own fire is the poke and the route adds none. It fires the shared closure held
on the runtime (`Runtime.StatusSignal`) itself only where the fold wrote nothing, which is the case
the writer never reaches: one poke per boundary either way. A **headless** session's Claude runs the managed hooks but has no
`$KUBECODER_SESSION_NAME`, so they no-op there and the engine's own in-process signal stays that
kind's only path — no double poke.

**One change has no producer to fire from**: a tmux session dying on its own, which no writer in
this process drove. The reaper covers it — it samples tracked tmux sessions every few seconds and
persists the death through the registry writer above
([../sessions/status-machine.md](../sessions/status-machine.md)) — so that one poke is **sampled**
rather than instantaneous, with ~3s, roughly one tick, as its freshness floor. The `/status` read
itself is live either way: the session set derives each state from tmux liveness as it answers.

**No transition allowlist.** Firing from a writer unconditionally means the registry's boot-restore,
its SIGTERM running→was-running flip and a queued-nudge write fire too. All are harmless:
boot-restore runs before any controller subscriber connects, so the best-effort hub drops it, and
the other two move only worker-internal registry fields `/status` does not surface, so the
controller's change-gate suppresses the no-op re-render.

Both session kinds reach the controller on the same terms: `/status` carries the whole cross-kind set
([surface-3.md](surface-3.md)), and every change to it — either kind's create, end or reap, and either
kind's turn boundary — pokes.

**Agent notifications** — forwarded by the MCP `notification` tool handler
([mcp-server.md](mcp-server.md)) for the controller to turn into a Telegram notification.

## The other two SSE channels

This is not the worker's only stream, and the three are deliberately distinct:

- the **open-session channel** on the localhost listener, over a separately-typed hub so a
  cross-delivery cannot compile ([localhost-subpath.md](localhost-subpath.md));
- the **headless response stream**, which is per-session and does use named events
  ([surface-3.md](surface-3.md)).
