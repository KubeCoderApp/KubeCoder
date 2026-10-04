# Typed input: the answer sent below, and the prompt deleted (D173)

The bot has exactly **two** flows that read typed operator text — the create flow's fuzzy search
(`search_repos`) and the rename capture (`rename_capture` → `_do_rename`).

## The answer lands below the input, and nothing is left in place

The operator's typed line is a message of their own, so the bot answers it with a fresh send below
it, after the controller call: the match picker, or the env card under its new name. That send
becomes the chat's live message, and the message it replaces as live — the picker the query
answered, the rename prompt — is the bot's own, so the bot deletes it (`_make_live`). The operator's
line stays: the bot deletes only what it sent. Nothing else is written: no placeholder before the
call, whose wait the typing indicator covers ([../runtime/typing-indicator.md](../runtime/typing-indicator.md)),
and no line recording the rename after it.

A refusal lands the same way, as a banner over the screen it answers
([refusals.md](refusals.md)):

| Flow | Refusal | Sent below the input | The flow |
| --- | --- | --- | --- |
| Create search | any | the picker the query answered | keeps waiting for a query |
| Rename | `name-conflict` | the rename prompt | keeps waiting for a name |
| Rename | any other | the env card, fetched again | ends |

A rename refused once its prompt is no longer live — the env gone, the prompt backed out onto the env
list — re-sends that live view under the banner instead, and one whose card cannot be fetched again
lands on Home under it.

This is **typed-input-only**. A button flow already has the tapped message on screen to edit in
place — including the rename prompt's own `Clear`, a tap routing into the same `_do_rename`, which
edits the prompt into the card.
