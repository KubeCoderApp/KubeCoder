# Bot documentation index

Topic-area documentation for the KubeCoder bot. This file is a pure fan-out: each entry
links a topic area with a one-line description. Read the file for the area you're working in.

- [code-style.md](code-style.md) — ruff ruleset (py313, line 100, E/W/F/I/B/C4/UP), type
  hints, async/error-handling conventions, and the logging-hygiene rule (never leak the
  Telegram token into logs).
- [testing.md](testing.md) — how the bot is tested: the in-process PTB integration pattern,
  the `conftest.py` fixtures (recording transport, `FakeController`, in-process `Driver`),
  the contract test for the controller client, and what "covered" means.
- [conventions.md](conventions.md) — the bot's structural conventions: the PTB
  Application/handler topology, the dispatcher/callback-data pattern, the `ControllerClient`
  (httpx) usage, render/state separation, the reconcile-from-controller model, config +
  Telegram chat-id gating, and the offline-boot rule.

### Telegram UX language (`ux/`)

The rules that govern how messages and buttons read to the operator (the *language*, as opposed
to the structural mechanics in `conventions.md`).

- [ux/navigation.md](ux/navigation.md) — the click-first model (D040), the entry surface
  (slash-command menu + inline intro), and the `« Back` control (D094) with its routing table.
- [ux/button-rows.md](ux/button-rows.md) — inline-keyboard shaping: the per-status env-detail
  keyboards, the ≤1-single-button-row + back-pairing rules, no-Refresh-on-detail, and the
  minimal-emoji button-glyph rule.
- [ux/status-formatting.md](ux/status-formatting.md) — the status icon/word maps, the single
  header line, event-driven word overrides, the status_reason rider, and length budgets.
- [ux/confirmations.md](ux/confirmations.md) — the `Yes, <verb>` confirm dialogs and their
  body copy, confirm-on-fuzzy create (D076), the three-choice sync dialog, and inline refusals.
- [ux/tunnel.md](ux/tunnel.md) — the dynamic Open/Start tunnel control and the one-off
  device-login message (D089).

## Maintaining this index

When you add a new topic-area doc under `docs/`, add a one-line entry here. Keep this file a
pure fan-out — descriptions only, no prose that belongs in the topic files themselves. When a
convention changes, update the topic file, not this index.
