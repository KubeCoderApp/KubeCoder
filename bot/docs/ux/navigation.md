# Navigation: the click-first model, the entry surface, and `« Back`

How the operator moves through the bot, and the one control that takes them back.

## Click-first (D040)

There is one command, **`/start`**, and everything else is a tap. The per-env actions (Stop, Start,
Restart, Delete, Sessions, …) live on that env's **detail** view — never as a command you type an env
id into. The whole surface is usable from a phone with thumbs, because the operator never has to
remember or type an argument.

Two typed-text exceptions exist, and only two: the create flow's fuzzy search and the rename capture.
Both are covered in [typed-input.md](typed-input.md).

**The operator can always get un-stuck.** `/start` renders Home and puts the action bar back. Stray
text, an unknown command (a bare `/` included) and a non-text message each re-send the current view
below them, or Home when no live view is known (`resend_view`); an edited message is ignored. The
action bar is always one tap away. What ends a half-finished flow is
[a rule of its own](#a-live-create-or-rename-ends-when-the-operator-goes-elsewhere-d264).

## The entry surface (D093)

The entry surface is a **persistent reply-keyboard action bar** and the **Home hub**.

**The action bar** — `action_keyboard()` builds a `ReplyKeyboardMarkup` of one row, three plain-text
buttons in order: **Create**, **Envs**, **Home**. No emoji (the rule in
[button-rows.md](button-rows.md) covers reply-keyboard labels too) and no Help button. It is
`is_persistent=True` + `resize_keyboard=True`, so once shown it stays for the chat and is the primary
way to act. A press arrives as the operator's own text message, so the screen it opens is sent below
it: the bar is also how the operator brings the UI back into view.

**`/start` installs it, with a carrier message that stays.** A reply keyboard can only ride a fresh
send, and a message sent with one cannot be edited
([../runtime/message-path.md](../runtime/message-path.md)), so the live message never carries it.
`keyboard_carrier(manual_url)` is a message of its own carrying the bar and nothing else, its text
the welcome the operator signed off:

> I can help you create and manage your KubeCoder environments. If you're new to KubeCoder, please
> see the manual (*manual link*).
>
> You can use the bar below to get around.

The link is the deployment's own manual: `KUBECODER_MANUAL_URL` where the deployment sets it
([../conventions.md](../conventions.md)), else what the controller answers at that moment
([own-address.md](../../../controller/docs/architecture/own-address.md)). It is an anchor whose text
is the address itself, HTML-escaped, with no preview. While KubeCoder has no address, or the
controller doesn't answer, the sentence on the manual is left out and the rest of the welcome goes
out as it is. Every `/start` — with or without a live message known, and mid-flow too — sends the
carrier silently and then Home below it. Nothing deletes, records or edits a carrier, so the welcome
stays above the app's message, and a repeat `/start` adds one more and leaves the earlier ones where
they are. `/start` is the only send that installs the bar. Any other fresh send — a chat's first
message other than `/start`, the first send after a bot restart — is the view alone; a chat that has
lost the bar gets it back with `/start`.

That the bar stays in a client is Telegram client behaviour the in-process transport cannot prove.
The suite pins the payloads, its fake Telegram refusing an edit of a bar-carrying message as Telegram
does (`conftest.RecordingRequest`); the bar staying is a hand-verified check on a live client.

Create enters the create flow, as the hub's Create does; Envs opens the active env list, as the hub's
Environments does; Home opens the hub below. The labels are routed by dedicated handlers so a press
is never swallowed by the fuzzy search or captured as a display name
([../runtime/handler-topology.md](../runtime/handler-topology.md)). Mid-workflow, `Envs` and `Home`
abandon the half-finished create or rename and run the hub action; `Create` re-enters the create
flow. A repo literally named `Create` / `Envs` / `Home` is therefore unsearchable mid-create — an
accepted edge. Abandoning is not special to the bar: it is what
[every door but the flow's own](#a-live-create-or-rename-ends-when-the-operator-goes-elsewhere-d264)
does.

**The Home hub** — `home()` is a short orienting line over five inline buttons: **Create**,
**Environments**, **Timers**, **Capacity**, **Clients**. It is what `/start` and the bar's third slot
open, and what the four top-level screens back out to. No frame repaints it.

It is a screen of its own, apart from the bar, because one message carries one `reply_markup`
([../runtime/message-path.md](../runtime/message-path.md)): the bar rides its carrier, the five routes
ride the hub. The Timers list and the clients screen have no typed command: the hub is their only way
in. `Environments` and the bar's `Envs` are the same screen (`m:ls`) under two labels: the bar's is
shortened to fit its row, the hub's spells it out.

**There is no native slash-command menu.** `set_my_commands` is never called, and startup actively
**clears** any menu a previous build may have left ([../runtime/http-service.md](../runtime/http-service.md)).
`/start` needs no menu entry: Telegram's Start button sends it on first contact. What an empty chat
shows is the bot's profile description, which startup sets on every boot and which carries the
orientation text.

## D273 — the env list shows every env not cleanly stopped, and **Stopped** the rest

The operator asked for the list to show only active environments, with a button named **Stopped**
for the rest. They ruled what "cleanly stopped" means: status `stopped`, `mode` normal, and no open
issue, warning or error alike (`render._cleanly_stopped`). So a stopped env still carrying a
warning, or in recovery mode, stays on the active list, where its problem is in view. `EnvList`
names the two lists, each value the `m:` arg that opens it: `active` (`m:ls`) and `stopped`
(`m:stopped`).

- **Every way in opens the active list**: the bar's `Envs`, the hub's `Environments`, a tap whose
  view expired ([../runtime/callback-data.md](../runtime/callback-data.md)) and the repo picker's
  `« Back`. **Stopped** sits beside Create on the active list's control row, over a lone `« Back`,
  with no count. The Stopped list's one control is a `« Back` to the active list
  ([button-rows.md](button-rows.md)).
- **The card backs out to the list it was opened from.** The Stopped list's rows open the card with
  `es:<envId>` rather than `e:<envId>` ([../runtime/callback-data.md](../runtime/callback-data.md)).
  The chat's live view holds that origin (`EnvView.origin`), so the card keeps it in every state,
  under every screen of the env reached from it, and across its repaints.
- **When the env is gone, every screen of it backs out there too.** A `gone` frame repaints any
  screen of the env — its card, a confirm dialog, the rename prompt, the launch-folder picker, the
  Sessions or Headless list, a session's detail or stop confirm — into the env list the card came
  from ([../runtime/event-rendering.md](../runtime/event-rendering.md)); a Delete the controller
  answers as already gone lands there too.
- **The live list repaints as the list it shows**, so an env that stops or starts moves from one
  list to the other by itself.
- **The filter is the bot's own**, over the fleet it already fetches or holds. The controller, the
  wire contract, the MCP tools and the VS Code extensions list every environment as before.

## The back control — `« Back` (D094)

Every back or cancel control renders the **word** `« Back`: a `«` chevron, a space, then `Back` —
never a bare `«` glyph. A lone chevron is a guessable-but-unlabelled affordance; one labelled standard
makes the control unambiguous and identical across every view, so the operator learns it once.

It is a **label** standard, not a target standard. `_HOME_BACK` carries the common target, the hub
(`cb(CB_MENU, "home")`). `_list_back(origin)` points at an env list (`m:ls` or `m:stopped`), and
`_BACK` is its active-list instance. Every other view reuses the same label pointing somewhere else.
Two targets are not fixed at all. An env card backs out to the list it was opened from (D273,
above). A session detail and its stop confirm back out to whichever of the two session screens the
row came from, read off the row's ref ([../runtime/callback-data.md](../runtime/callback-data.md)):

| View                                          | `« Back` routes to              |
| --------------------------------------------- | ------------------------------- |
| Active env list / Timers list / capacity view / clients list (the shared `_HOME_BACK`) | the **Home hub** |
| Stopped env list                              | the **active env list**         |
| Env detail, in every state                    | the env list it was opened from |
| Repo picker (the shared `_BACK`)              | the **active env list**         |
| Repo-create confirm                           | the picker generation it came from |
| Delete / reset / stop / kill / restart confirm | that env's detail             |
| Rename prompt                                 | that env's detail               |
| Sessions list                                 | that env's detail               |
| Headless screen                               | the **Sessions list**           |
| Session detail                                | the screen its row came from    |
| Session stop confirm                          | that **session's detail**       |
| Launch-folder picker                          | the **Sessions list**           |
| Clients list row → client detail              | the **clients list**            |
| Client revoke confirm                         | that **client's detail**        |
| Timers list row → timer detail                | the **Timers list**             |
| Timer delete confirm                          | that **timer's detail**         |

The three views an answered enrollment alert is edited into deliberately carry **no** `« Back`
([confirmations.md](confirmations.md)): the request is settled, so there is nothing to go back to. A
stale tap needs none of its own: a superseded session, launch-folder or **clients** tap lands on the
env list under the `That view expired` banner, and a superseded **Timers** tap on the Timers list
itself ([../runtime/callback-data.md](../runtime/callback-data.md)).

The back control is always the **last** button in a keyboard; where it sits in the rows is governed by
[button-rows.md](button-rows.md).

## A live create or rename ends when the operator goes elsewhere (D264)

The two typed-input flows ([typed-input.md](typed-input.md)) wait for the operator's next message, and
a flow that waits can be walked away from. What closes that is a class rule, not a list of buttons:

- **A door elsewhere ends it.** A keyboard press, `/start`, and every inline button neither the live
  state nor the conversation's entry points claimed end the flow, *and* the door still does what it
  says: `/start` lands on Home, the press runs its hub action, the button renders its screen.
  `Create` re-enters the create flow.
- **What names no screen ends nothing.** Any other command, a message carrying no text and a forward
  re-send the live view — the flow's picker or prompt — below them, and the flow keeps waiting. An
  in-place edit of an earlier message is ignored.

The flow's own controls — the picker's repo buttons and its confirm, the rename prompt's `Clear` —
are the exception, because those *are* the affirmative next step. The rename prompt's `« Back` is the
flow's own too: it ends the rename and renders the card.

A message the bot sends ends no flow. In a UI chat a push only repaints, and in a chat that is an
alerts chat as well, an alert landing below the prompt leaves the flow waiting: the typed answer is
answered below it.

The wiring — the fallback classes — is [../runtime/handler-topology.md](../runtime/handler-topology.md).
