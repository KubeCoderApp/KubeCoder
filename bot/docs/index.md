# Bot documentation

Design and conventions for the Telegram adapter. This page is a pure fan-out: one line per doc — read
the entry for the area you are changing.

## Start here

- [conventions.md](conventions.md) — the two rules everything else follows: the bot holds no business
  config and no env state (D017/D062), plus the module map, the `BotContext` wiring, the token-less
  offline boot, and the six environment variables including the chat-id allow-list.

## The runtime (`runtime/`)

The structural mechanics — what claims an update, what leaves for Telegram, what talks to the
controller.

- [runtime/handler-topology.md](runtime/handler-topology.md) — the registration order and why it is
  load-bearing: the group `-1` auth gate, the single merged create+rename `ConversationHandler`, the
  callback dispatcher's four verb shapes, and the ack / refuse / last-resort-error trio.
- [runtime/callback-data.md](runtime/callback-data.md) — the three `callback_data` addressing forms
  under Telegram's 64-byte cap (D146): the env id inline, the `envtok`-keyed stash for env sub-items,
  and the `/create` picker's per-render generation token — plus how each one degrades on a miss.
- [runtime/message-path.md](runtime/message-path.md) — `send_or_edit`, the single outbound path: edit
  vs. fresh send, the one-`reply_markup` rule, and why a bar-carrying message can never be edited.
- [runtime/controller-client.md](runtime/controller-client.md) — surface ①: verbatim wire models, the
  three sources of a `ControllerError` including a synthesised `controller-unreachable`, and the two
  deliberate status special cases.
- [runtime/http-service.md](runtime/http-service.md) — the FastAPI app: the startup sequence and why
  it pulls no state, what a restart actually costs, the in-cluster-only
  Service the surface fits, the health probes, and the four-step `/callbacks` sink.
- [runtime/event-rendering.md](runtime/event-rendering.md) — surface ② rendering: edit-tracked vs.
  broadcast-fresh, the per-env lock and stale-by-time high-water mark (D142), notification loudness
  (D107) splitting by path rather than by type, the three untracked standalone broadcasts, the
  fleet-wide env-list refresh and the one lock that orders every writer of it, and the
  event-driven header word — including what `environment.updated`'s absence from the map costs the
  card.
- [runtime/typing-indicator.md](runtime/typing-indicator.md) — the `sendChatAction` indicator (D174):
  why it waits 0.75 s before its first send, why the seam is the handler entry point, and why
  `_ACTIVE` is a process-lifetime flag whose release has to be structural.

## Telegram UX (`ux/`)

How messages and buttons read to the operator.

- [ux/navigation.md](ux/navigation.md) — the click-first model (D040), the entry surface — persistent
  reply-keyboard action bar plus guidance-only intro, and **no** native slash-command menu (D093) —
  and the `« Back` word standard with its per-view routing table (D094).
- [ux/typed-input.md](ux/typed-input.md) — the two typed flows (D173): the bar-carrying placeholder
  sent before the controller call, and the consume-vs-keep-navigation rule for the message it
  supersedes, including why the tracking must move first.
- [ux/button-rows.md](ux/button-rows.md) — the per-status env-detail keyboards including the three
  running variants the two conditional entry controls produce, the two row-shaping
  rules and who is exempt, no-Refresh-on-detail, the other keyboards — including the visible-name
  ordering the env list and `/capacity`'s rows share, and the Sessions list's collision suffix — and
  the minimal-emoji rule.
- [ux/status-formatting.md](ux/status-formatting.md) — the status icon/word maps and the single header
  line, the warning triangle that displaces a running env's ✅ on its card and its list row alike,
  event-driven word overrides, the display-label fallback and where it is resolved, and the value
  formatters (the session title and its
  no-fallback rule, relative age, `/work`-relative cwd D087, capacity `Gi`, the capacity view's
  admission pair and its uncapped case, and the render-side capacity percentage with the cases that
  drop it entirely).
- [ux/env-card.md](ux/env-card.md) — what `env_detail` composes: the generic issues channel, the
  three-form setup section with its Headlamp link (D108), the port links, the samba UNC line and its
  three gates, the SSH target line and why its first gate is a url rather than a capability bit —
  plus the bodies of the two bot-rendered standalone broadcasts, the issues
  notification and the restart broadcast.
- [ux/length-budgets.md](ux/length-budgets.md) — how the ~4096-char limit is held: `_clamp_escaped`
  and its three cuts — including the two-ended one that keeps a producer's remedy on an over-long
  issue detail — its no-escaping sibling `_clamp_plain` at the one clamped button label, the
  per-field caps, the two budget-driven sections, and the charging rule that makes failed setup
  steps give way rather than the message.
- [ux/confirmations.md](ux/confirmations.md) — the `Yes, <verb>` dialogs and their copy, confirm-every-
  create, the two selection steps that are not gates (D104), and the one destructive action
  deliberately left ungated.
- [ux/refusals.md](ux/refusals.md) — how a `problem+json` refusal renders inline, the three
  special-cased types including the `internal` detail suppression, and the leak that suppression does
  **not** cover.
- [ux/tunnel.md](ux/tunnel.md) — the dynamic Open/Start tunnel button and the deployment-wide
  capability flag that gates it, the one-off device-login message, and the URL-scheme rule both
  transports' controls are shaped by.

## Style and testing

- [code-style.md](code-style.md) — ruff config, typing, the single-path async rule, where a blanket
  `except` is allowed, and the never-log-the-token rule.
- [testing.md](testing.md) — the nine suites, which one a change belongs in, the three different
  controller boundaries (fake, mocked transport, real app in process), and the second cross-app
  suite that measures the controller's issue prose against the render budgets.
- [test-harness.md](test-harness.md) — `conftest.py`: the recording transport, the `Driver`, the canned
  builders, the two mid-round-trip hooks, and the yields-nothing-by-default trap.

## Maintaining this index

One line per doc, and nothing that belongs inside the doc itself. Add a line when a doc is added,
delete it when a doc is removed — no stale links, no tombstones.
