# Bot documentation

Design and conventions for the Telegram adapter. This page is a pure fan-out: one line per doc — read
the entry for the area you are changing.

## Start here

- [conventions.md](conventions.md) — the two rules everything else follows: the bot is a pure adapter
  over surface ①, holding no business config and nothing durable (D017/D062), and it — not the
  controller — decides what the operator is told; plus the module map, the `BotContext` wiring and its
  five `bot_data` services, the token-less offline boot, and the seven environment variables including
  the two chat roles from two static lists (D285) — the UI chats, also naming who may tap an alert's
  buttons, and the alerts chats, empty refusing startup — and the manual address the `/start` welcome
  links, which the controller tells where it is unset.

## The runtime (`runtime/`)

The structural mechanics — what claims an update, what leaves for Telegram, what talks to the
controller.

- [runtime/handler-topology.md](runtime/handler-topology.md) — the registration order and why it is
  load-bearing: the group `-2` input gate that passes a UI chat whole and an alerts chat's alert-button
  taps alone, the group `-1` alert buttons, the chat lock every UI handler holds, the single merged
  create+rename `ConversationHandler` and the four narrow-to-wide fallbacks that carry D264's rule,
  the message filters that say which shape is the operator answering and ignore an edit, the callback
  dispatcher's four verb shapes, the ack / refuse / last-resort-error trio, and where each entry
  point — the bar and the Home hub alike — sends the operator.
- [runtime/callback-data.md](runtime/callback-data.md) — the three `callback_data` addressing forms
  under Telegram's 64-byte cap (D146): the target's own id inline (an env, or an enrollment request
  whose width the wire contract settles), the message-scoped `envtok` stash for env sub-items with the
  row ref that names which of an env's two session screens a row belongs to, and the per-render
  generation token the create flow's picker, the clients screen and the Timers screens share, the Timers
  list keeping one per message — plus how each one degrades on a miss.
- [runtime/message-path.md](runtime/message-path.md) — `messaging.py`, the one outbound module: send
  or edit, the best-effort delete and the per-chat alert send; edit vs. fresh send, the
  one-`reply_markup` rule, why a bar-carrying message can never be edited, and silent vs. loud.
- [runtime/live-message.md](runtime/live-message.md) — the one live message a UI chat holds, below
  the carriers `/start` keeps (D286): the view record, `_show` the one writer — a tap edits, a send
  is answered below and the message it replaces deleted, no carrier on any send of its own, the
  gone-edit fallback, stash slots moved with the view —
  best effort by Telegram's limits, the chat lock and what a handler's write leaves the repaint, and
  the live view re-sent for anything that names no screen.
- [runtime/controller-client.md](runtime/controller-client.md) — surface ①: verbatim wire models and
  the one method that keeps its envelope whole for the two callers that need it, the
  three sources of a `ControllerError` including a synthesised `controller-unreachable`, the two
  deliberate status special cases, the clients section's two calls and why it must gain no third, the
  timers section's two, and
  the one method that raises past all of it — the fleet stream, on its own long-read timeout.
- [runtime/http-service.md](runtime/http-service.md) — the FastAPI app: the startup sequence, what the
  connect-time fleet fetch is and is not, what a restart actually costs, and the health probes that
  are the bot's whole inbound surface.
- [runtime/fleet-subscription.md](runtime/fleet-subscription.md) — the one long-lived connection to
  `GET /stream`: subscribe-then-fetch, every failure a reconnect at a bounded backoff, frames
  dispatched in arrival order on one task (D142) instead of ids and locks, the four edits a new frame
  kind takes and the fallthrough-free ladder that makes a missed one reach nothing, the kind it drops
  unlogged, the three channels it renders that the controller seeds on connect, and why the bot keeps
  no cursor.
- [runtime/fleet-view.md](runtime/fleet-view.md) — the fleet the bot holds and what it decides a
  change means: the replacing silent seed, the three alerts an observation fires — an arrival at
  error, a repo cleanup pending on arrival at running, a restart read off the pod's own facts — and
  the lifecycle moments that fire none.
- [runtime/event-rendering.md](runtime/event-rendering.md) — what a pushed frame does: each kind's
  fold, mark and alerts, why ordering is the subscription's and not this module's (D142), the
  deferred per-chat repaint at most once a second with the latest frame winning, what each live view
  follows and where it backs out to once its subject is gone — the two guards on a session leaving
  its set included — the re-stash in the same act, the connect-time seed that converges the live
  messages silently and by edit alone, loudness by chat role (D107), and the eight alerts, the
  enrollment prompt posted once per request.
- [runtime/timers.md](runtime/timers.md) — the timers held off the timer channel (the bot lists
  none), the loud alert for a skip, a failure or a forced stop that ended someone's sessions it
  watched happen and the silence for everything else (D271), a one-off's retries alerting once, as
  they run out (D305), the seed that clears them, each reason's words and the judged lines, the
  forced-stop alert's words, the Timers screens that follow the channel and a run waiting for a
  slot, and times read in the timer's own zone with no zone named.
- [runtime/typing-indicator.md](runtime/typing-indicator.md) — the `sendChatAction` indicator (D174):
  why it waits 0.75 s before its first send, why the seam is the handler entry point, and why
  `_ACTIVE` is a process-lifetime flag whose release has to be structural.

## Telegram UX (`ux/`)

How messages and buttons read to the operator.

- [ux/navigation.md](ux/navigation.md) — the click-first model with `/start` its one command and
  anything else sent re-sending the current view (D040), the entry surface — persistent
  reply-keyboard action bar installed by the welcome `/start` sends and keeps, the Home hub its
  third slot opens with its five routes, and **no** native slash-command menu (D093) — the two env lists, every env not
  cleanly stopped and **Stopped** the rest, with the card, and every screen of an env gone, backing
  out to the one it came from (D273), the `« Back` word standard with its per-view routing table
  (D094), and the rule that ends a live create or rename when the operator goes elsewhere, and on
  nothing the bot sends (D264).
- [ux/typed-input.md](ux/typed-input.md) — the two typed flows (D173): the answer sent below the
  operator's input, the bot's prompt it replaces deleted and nothing left in place, and where a
  refused search or rename lands.
- [ux/button-rows.md](ux/button-rows.md) — the per-status env-detail keyboards including the three
  running variants the two conditional entry controls produce, the two-buttons-to-a-row limit
  every inline keyboard keeps, the two env-detail row-shaping rules and who is exempt, Refresh as
  the affordance for what the stream does not push, the other keyboards — including the
  visible-name ordering the env list and the Capacity view's rows share, the line that names what a fetch
  withheld (D248), the two session screens and the collision suffix they share, the Home hub's three
  rows and the Timers list and detail — and the minimal-emoji rule.
- [ux/status-formatting.md](ux/status-formatting.md) — the status icon/word maps and the single
  header line, the warning triangle that displaces a running env's ✅ on its card and its list row
  alike, the word that is always the env's own status, the display-label fallback and where it is
  resolved, and the value formatters (the session title and its no-fallback rule, relative age,
  `/work`-relative cwd D087, capacity `Gi`, the capacity view's admission pair, its overflow and
  exempt clauses and its uncapped case, and the render-side capacity percentage with the cases that
  drop it entirely).
- [ux/env-card.md](ux/env-card.md) — what `env_detail` composes: the generic issues channel, the
  three-form setup section with its Headlamp link (D108), the port links, the samba UNC line and its
  three gates — plus the three alerts built from an env's snapshot: the repo-cleanup alert with its
  one control, the one-line failed alert and the one-line restart alert.
- [ux/length-budgets.md](ux/length-budgets.md) — how the ~4096-char limit is held: `_clamp_escaped`
  and its three cuts — including the two-ended one that keeps a producer's remedy on an over-long
  issue detail — its no-escaping sibling `_clamp_plain` at the one clamped button label, the
  per-field caps and the two count caps, a timer's detail and alerts held under the limit, the two
  budget-driven sections, and the charging rule that makes failed setup steps give way rather than
  the message.
- [ux/confirmations.md](ux/confirmations.md) — the `Yes, <verb>` dialogs and their copy, confirm-every-
  create, the two selection steps that are not gates (D104), the enrollment prompt that is itself the
  gate with three button-less terminals behind it, and the one destructive action deliberately left
  ungated.
- [ux/refusals.md](ux/refusals.md) — a `problem+json` refusal as a banner over the view acted from —
  where it lands for a tap, a send, a message not live and an alert's button — the three
  special-cased types including the `internal` detail suppression, and the leak that suppression does
  **not** cover.
- [ux/tunnel.md](ux/tunnel.md) — the dynamic Open/Start tunnel button and the deployment-wide
  capability flag that gates it, the one-off device-login alert, and the URL-scheme rule both
  transports' controls are shaped by.

## Style and testing

- [code-style.md](code-style.md) — ruff config, typing, the one-outbound-module async rule, where a blanket
  `except` is allowed, and the never-log-the-token rule.
- [testing.md](testing.md) — the sixteen suites, which one a change belongs in, the three different
  controller boundaries (fake, mocked transport, real app in process), and the second cross-app
  suite that measures the controller's issue prose against the render budgets.
- [test-harness.md](test-harness.md) — `conftest.py`: the recording transport and the chats it models,
  the `Driver` and its settling frame helpers on a fake clock, the default settings' two chats, the
  canned builders, the two mid-round-trip hooks, and the yields-nothing-by-default trap.

## Maintaining this index

One line per doc, and nothing that belongs inside the doc itself. Add a line when a doc is added,
delete it when a doc is removed — no stale links, no tombstones.
