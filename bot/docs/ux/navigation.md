# Navigation & the back control

How the operator moves through the bot, and the one control that takes them back. The bot is a
**click-first menu adapter** (D040): it holds no env state, and almost every action is a tap on a
button rather than a typed command with arguments.

## The click-first model

Commands are **parameterless**. Tapping a command (or its inline button) replies with the next set
of tappable options rather than acting directly — `/create` opens the repo picker, `/ls` lists the
envs as buttons, and the per-env actions (Stop, Start, Delete, …) live as buttons on that env's
**detail** view, never as top-level commands you have to type an env id into. This keeps the whole
surface usable from a phone with thumbs: the operator never has to remember or type an argument.

Two navigation fallbacks reinforce it (`handlers.py`): any **idle text** the bot doesn't recognise
re-dumps the intro, and **`/start` is equivalent to `/help`** — both return to the intro and exit any
in-progress workflow (e.g. a half-finished `/create`). A user can always get un-stuck by typing
anything.

## The entry surface

Two menus front the bot:

- **The native slash-command menu** — `BOT_COMMANDS` (`handlers.py`), registered with Telegram via
  `set_my_commands` on startup (`app.py`): `create` / `ls` / `capacity` / `help` / `start`. This is
  the `/`-menu Telegram shows in the compose bar.
- **The inline intro menu** — `intro()` (`render.py`), two rows of inline buttons:
  `[Create] [List envs]` then `[Capacity] [Help]`. The labels are exactly `Create`, `List envs`,
  `Capacity`, `Help` — plain words, no emoji (the minimal-emoji rule; see
  [button-rows.md](button-rows.md)).

## The back control — `« Back` (D094)

Every back/cancel control renders the **word** `« Back` (a `«` chevron, a space, then `Back`) —
never a bare `«` glyph. A lone chevron is a guessable-but-unlabelled affordance; one labelled
standard makes the control unambiguous and identical across every view, so the operator learns it
once. (Pinned by the back-label tests in `test_render.py`; acceptance BT-04, slice 031.)

It is implemented as a **label-only** standard: the shared `_BACK` constant (`render.py`) carries the
label and routes to the env list (`cb(CB_MENU, "ls")`); the confirm dialogs and sub-views reuse the
same `« Back` label but point at a different target. Where the back control goes depends on the view:

| View                              | `« Back` routes to        |
| --------------------------------- | ------------------------- |
| Env detail (the shared `_BACK`)   | the env list              |
| Repo picker / capacity / help     | the intro (`m:help`)      |
| Repo-create confirm               | the matches list (`rbk`)  |
| Delete / reset confirm            | that env's detail         |
| Sessions list + session confirms  | that env's detail         |
| Sync dialog / sync result         | that env's detail         |

The back control is always the **last** button in a keyboard, and rides the bottom row beside another
control rather than sitting alone wherever a view allows it — see [button-rows.md](button-rows.md) for
the row-shaping rules that govern its placement.
