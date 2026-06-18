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

## Maintaining this index

When you add a new topic-area doc under `docs/`, add a one-line entry here. Keep this file a
pure fan-out — descriptions only, no prose that belongs in the topic files themselves. When a
convention changes, update the topic file, not this index.
