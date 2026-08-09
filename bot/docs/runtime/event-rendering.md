# Rendering surface-② events

`EventRenderer` (`events.py`) turns a surface-② event into a Telegram message. It is **not** a PTB
handler — it is driven by the `/callbacks` sink's background task
([http-service.md](http-service.md)), which has already de-duplicated by event id, so every envelope
reaching it is new.

## Edit the tracked message, or broadcast fresh

`_render_event` asks `BotState.messages_for(env_id)` which messages render this env:

- **Something is tracked** → edit each of them in place. A failure is logged per message and does not
  abort the rest; the message may simply be gone.
- **Nothing is tracked and the event is broadcastable** → post a fresh message to **every**
  allow-listed chat and track the resulting id, so later events for that env edit instead. This is
  how an env created out-of-band, or seen after a restart, attaches itself.

The `deleted` event is the one non-broadcast case: it renders the terminal line only into messages
that already exist, then untracks the env. There is no point announcing the deletion of an env the
chat never saw.

Failures are isolated per chat throughout — one chat that the bot can no longer write to must never
block delivery to the others.

## Ordered, at-most-latest display per env (D142)

Surface ② is declared **at-least-once and unordered**, and the sink renders each event in its own
background task, so two events for one env can race. `EventRenderer` imposes an ordered display at
the edge, per env, with two pieces:

- **A per-env `asyncio.Lock`** (`_env_locks`, keyed on `env_id`) around the whole event render.
  Different envs take different locks and still render concurrently — the serialization is per env,
  never global.
- **A per-env high-water mark** (`_last_rendered`, keyed on `env_id`) holding the last rendered
  `EventEnvelope.time`. An event **strictly older** than the mark is dropped and logged. The compare
  and the render share one critical section, so two tasks can never both pass the check before either
  renders. So `stopping` → `stopped` renders in order and a late `stopping` never overwrites
  `stopped`; equal times and the first event for an env render normally.

The mark is deliberately **not** cleared on `deleted`. It is a timestamp, and env ids carry a fresh
random suffix and are never reused, so a genuinely new env always has a newer time and is never
blocked — whereas clearing it would let a stale post-`deleted` event re-render, which is exactly the
out-of-order this closes. Both dicts live for the process and are as disposable as the rest of
`BotState`.

`agent.notification` is handled **before** the lock and sits outside this ordering entirely: it is its
own standalone message, not a lifecycle-state snapshot, so there is nothing for a high-water mark to
protect.

## Notification loudness (D107)

`disable_notification` is computed here and nowhere else
([message-path.md](message-path.md)). Loudness splits by **path**, not by event type. On the **card**
path a fresh broadcast is silent for every event that renders the env card — the lifecycle types and
the `environment.updated` detail re-render alike — except `environment.error`, which is loud. Edits
inherently never notify, so the flag is irrelevant there. The three standalone broadcasts below are
all **loud**: a standalone message exists because the operator should see the thing now, and none of
them opts out of `send_or_edit`'s default.

The `EventType` → loudness decision is made in `_render_envelope` and passed down as an opaque bool,
keeping `_render_event` ignorant of event types.

## The three standalone broadcasts

All three are **fresh and untracked** on purpose — tracking one would re-point the env's event edits
at it and orphan the real detail card. The last two share one send path (`_broadcast_fresh`), which
is `send_or_edit`'s fresh send with the same per-chat error isolation as the lifecycle broadcast and
no degrade branch: a bot-rendered message is already escaped and budgeted.

- **`agent.notification`** carries the agent's own text and is sent **verbatim** so the agent's
  Telegram HTML renders. On a Telegram `BadRequest` — malformed markup, or an over-length body — the
  message is re-sent HTML-escaped and clamped
  (`render.agent_notification_degraded`), so a broken ping arrives *degraded* rather than being lost.
  The degrade is per chat: a chat that accepted the verbatim send never sees the fallback, and a
  well-formed in-budget notification never reaches the escape path at all.
- **The issues notification** fires on `environment.started` when the snapshot has a repo cleanup
  pending. `started` covers every completed resume, manual and auto-start alike, so this gives one
  notification per start without double-firing; the handler-driven `/start` response deliberately
  does not surface it. Its content and its single control are in
  [../ux/env-card.md](../ux/env-card.md).
- **The restart broadcast** fires on **every** `environment.restarted`, alongside the card render
  that event already does. An involuntary restart is a *transient* fact: the card can only say that
  one happened and then keeps saying it until its next re-render, so the reason goes out as its own
  message, which is over once read. It is deliberately **not** gated on the reason being present —
  a snapshot that lost it, or a `pod`-less one, degrades to a bare `Restarted` line rather than
  suppressing the message, since suppressing it would tell the operator nothing at all about a
  restart the controller thought worth an event. Its content and its single control are in
  [../ux/env-card.md](../ux/env-card.md).

## The event-driven header word

Every non-deleted event renders the full env card from the `Environment` snapshot it carries, with one
override: `_EVENT_HEADER_WORD` supplies a header **word** more specific than the status alone
(`ready` → `Ready` vs `started` → `Resumed`, both of which are the `running` status). The icon is
never overridden. The map and the rest of the header rule are in
[../ux/status-formatting.md](../ux/status-formatting.md).

`environment.updated` — the controller's detail re-render — has **no** entry there, so it heads the
card with the env's own status word: no lifecycle moment happened, so the env's own word is the honest
header. It costs the card a curated word in four cases:

- a **bring-up card** reads `Provisioning` rather than `Creating…` — a bring-up re-renders several
  times before the env leaves `provisioning`, so this is the case on a path every env walks;
- a **freshly ready env** flips `Ready` → `Running` at its next detail re-render;
- an **already-errored env** reads `Error` rather than `Failed`, and — where no card is tracked —
  that re-render posts silently, while an `environment.error` broadcast is loud;
- a **`Resumed` / `Restarted`** card keeps its word until that env's next detail re-render.

Only the word moves: the icon, the `status_reason` rider, the buttons and the issues section come from
the snapshot either way.
