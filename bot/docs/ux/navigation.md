# Navigation: the click-first model, the entry surface, and `« Back`

How the operator moves through the bot, and the one control that takes them back.

## Click-first (D040)

Commands are **parameterless**. Tapping a command or a button replies with the next set of tappable
options rather than acting directly: `/create` opens the repo picker, `/ls` lists the envs as
buttons, and the per-env actions (Stop, Start, Restart, Delete, Sessions, …) live on that env's
**detail** view — never as a top-level command you type an env id into. The whole surface is usable
from a phone with thumbs, because the operator never has to remember or type an argument.

Two typed-text exceptions exist, and only two: the `/create` fuzzy search and the rename capture.
Both are covered in [typed-input.md](typed-input.md).

**The operator can always get un-stuck.** Any unrecognised text re-shows the intro; any unknown
command re-shows the intro; every command exits an in-progress workflow and then runs, with
`/start` and `/help` equivalent and both landing on the intro; and the action bar is always one tap
away. What ends a half-finished flow is
[a rule of its own](#a-live-create-or-rename-ends-the-moment-anything-else-happens-d264).

## The entry surface (D093)

The entry surface is a **persistent reply-keyboard action bar** plus guidance-only intro text.

**The action bar** — `action_keyboard()` builds a `ReplyKeyboardMarkup` of one row, three plain-text
buttons in order: **Create**, **Envs**, **Home**. No emoji (the rule in
[button-rows.md](button-rows.md) covers reply-keyboard labels too) and **no Help button** — `/start`
and `/help` stay typed commands. It is `is_persistent=True` + `resize_keyboard=True`, so once shown it
stays for the chat and is the primary way to act.

A reply keyboard can only ride a **fresh send**, and only when the message carries no inline keyboard
([../runtime/message-path.md](../runtime/message-path.md)), which gives it exactly three carriers: the
intro and the two typed-input placeholders. It first appears on the first such send (`/start`,
`/help`, or idle text) and persists; the placeholders are what bring it back after a flow that could
only edit.

Create and Envs drive the same code path as the command of that name — the `/create` flow and `/ls`;
Home has no command of its own and opens the hub below. The labels are routed by dedicated handlers
so a tap is never swallowed by the fuzzy search or captured as a display name
([../runtime/handler-topology.md](../runtime/handler-topology.md)). Mid-workflow, `Envs` and `Home`
abandon the half-finished create or rename and run the hub action; `Create` re-enters the create
flow. A repo literally named `Create` / `Envs` / `Home` is therefore unsearchable mid-create — an
accepted edge. Abandoning is not special to the bar: it is what
[every door but the flow's own](#a-live-create-or-rename-ends-the-moment-anything-else-happens-d264)
does.

**The Home hub** — `home()` is a short orienting line over five inline buttons: **Create**,
**Environments**, **Timers**, **Capacity**, **Clients**. It is what the bar's third slot opens, and
what the four top-level screens back out to. Nothing re-renders the hub, so landing on it drops every
claim its message held ([../runtime/event-rendering.md](../runtime/event-rendering.md)).

It is a screen of its own rather than five buttons added to the intro because one message carries one
`reply_markup` ([../runtime/message-path.md](../runtime/message-path.md)): the intro carries the
action bar, so it cannot also carry these. Two screens give the chat both — the bar rides every intro
and placeholder send, the five routes ride the hub — and the clients screen gains a tapped way in
where it had only `/clients`. The Timers list has no typed command: the hub is its only way in. `Environments` and the bar's `Envs` are the same screen (`m:ls`) under
two labels: the bar's is shortened to fit its row, the hub's spells it out.

**The intro** — `intro()` is **guidance text only**: it carries the action bar and **no inline
buttons at all**. Its copy reads as a friendly introduction rather than a command reference — it says
what KubeCoder is, names the three action-bar buttons as the primary way to act, and points at
`/help` for getting back to this screen. It enumerates no other typed commands and never mentions
`/start`. That is deliberate: the same view is what any unrecognised text gets back, so it is read
most often by an operator who typed something unexpected, and that operator needs an entry point, not
a syntax list.

**The manual link** is the intro's last line when there is one. `intro()` takes the address as an
argument rather than holding one of its own: it is `Settings.manual_url`
([../conventions.md](../conventions.md)), which the chart's bot Deployment renders from the
controller's `externalBaseUrl`. `kc`'s help footer derives from that same origin, so the two point at
one manual without either side naming an address.

**Unset ⇒ there is no manual line at all** — the `Full manual:` line and its anchor are omitted
together, so a bot whose Deployment sets no such variable renders an intro with no pointer rather
than a dead link.

When it is there it is an **HTML anchor in the text**, deliberately not a `url_button()`, and must
stay one: with one `reply_markup` per message and the reply keyboard winning, an inline button added
to the intro would be silently dropped. The anchor keeps both — one message, action bar intact, link
still tappable — and sprouts no preview card, because link previews are disabled on every send.

**There is no native slash-command menu.** `set_my_commands` is never called, and startup actively
**clears** any menu a previous build may have left ([../runtime/http-service.md](../runtime/http-service.md)).
The typed commands still work; they are simply not advertised in Telegram's `/` menu.

## D273 — the env list shows every env not cleanly stopped, and **Stopped** the rest

The operator asked for the list to show only active environments, with a button named **Stopped**
for the rest. They ruled what "cleanly stopped" means: status `stopped`, `mode` normal, and no open
issue, warning or error alike (`render._cleanly_stopped`). So a stopped env still carrying a
warning, or in recovery mode, stays on the active list, where its problem is in view. `EnvList`
names the two lists, each value the `m:` arg that opens it: `active` (`m:ls`) and `stopped`
(`m:stopped`).

- **Every way in opens the active list**: `/ls`, the bar's `Envs`, the hub's `Environments`,
  `view_expired`'s `Envs` and the repo picker's `« Back`. **Stopped** sits beside Create on the
  active list's control row, over a lone `« Back`, with no count. The Stopped list's one control is a
  `« Back` to the active list ([button-rows.md](button-rows.md)).
- **The card backs out to the list it was opened from.** The Stopped list's rows open the card with
  `es:<envId>` rather than `e:<envId>` ([../runtime/callback-data.md](../runtime/callback-data.md)).
  `BotState` holds that origin with the env's card claim, so the card keeps it in every state,
  under every screen that backs out onto it, and across its live refreshes
  ([../runtime/event-rendering.md](../runtime/event-rendering.md)).
- **Each list message refreshes as the list it shows**, so an env that stops or starts moves from
  one list to the other by itself.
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
| Rename prompt, and its retired form           | that env's detail               |
| Sessions list                                 | that env's detail               |
| Headless screen                               | the **Sessions list**           |
| Session detail                                | the screen its row came from    |
| Session stop confirm                          | that **session's detail**       |
| Launch-folder picker                          | the **Sessions list**           |
| Clients list row → client detail              | the **clients list**            |
| Client revoke confirm                         | that **client's detail**        |
| Timers list row → timer detail                | the **Timers list**             |
| Timer delete confirm                          | that **timer's detail**         |

Three views deliberately carry **no** `« Back`: the button-less terminals that a superseded message is
consumed into ([typed-input.md](typed-input.md)), the three an answered enrollment prompt is edited
into ([confirmations.md](confirmations.md)) — the request is settled, so there is nothing to go back
to — and the stale-tap recovery `view_expired()`, whose one control is labelled **Envs** rather than
`« Back` because it resolves to no env to go back to. A superseded **clients** tap lands on that same
terminal, its generation token resolving to no env either; the operator's way back to the screen is
`/clients` or the hub's `Clients` button. A superseded **Timers** tap does not: it lands on the
Timers list itself ([../runtime/callback-data.md](../runtime/callback-data.md)).
The `deleted` line is button-less when a `gone` frame renders it, and the handler's own already-gone
path wraps it with a `« Back` to the env list the card was opened from.

The back control is always the **last** button in a keyboard; where it sits in the rows is governed by
[button-rows.md](button-rows.md).

## A live create or rename ends the moment anything else happens (D264)

The two typed-input flows ([typed-input.md](typed-input.md)) wait for the operator's next message, and
a flow that waits can be walked away from. What closes that is a class rule, not a list of buttons:

- **Navigation.** Anything that is not the flow's own affirmative next step ends it — every command,
  and every button neither the live state nor the conversation's entry points claimed. The flow ends
  *and* the door still does what it says: the command runs, the button renders its screen. A message
  shape that names no screen — one carrying no text, an in-place edit of an earlier message, a
  forward — ends the flow and says only that, because there is nothing else to do.
- **Interleaving.** If any message the flow did not send appears in the chat while it waits for typed
  input, the flow is over from that moment. Its prompt is no longer the bottom of the chat, so the
  next line the operator types is not an answer to it.

The flow's own controls — the picker's repo buttons and its confirm, the rename prompt's `Clear` —
are the exception to the **navigation** rule only, because those *are* the affirmative next step.
They are **not** an exception to the interleaving rule: once a foreign message has landed, the flow is
dead for every one of its controls. `Clear` is itself a rename (an empty name resets the title to the
env id) and the confirm creates an environment, so a control surviving there would land the exact
mutation the cancellation exists to stop. The rename prompt's own `« Back` is the one step left
unguarded: it neither mutates nor keeps the flow alive, so guarding it would answer the single tap
that already ends the flow with a refusal instead of its screen.

**A refused step is answered, never swallowed.** `workflow_interrupted(flow)` says the flow was
cancelled and nothing was applied, and carries `view_expired`'s **Envs** control for the same reason
that terminal does — the screen the flow left behind is spent, so the recovery is a route on rather
than a retry. Without it the operator would watch a name they typed do nothing.

The wiring — the fallback classes, the `chat_data` flag the event renderer raises, and the two
wrappers that read and clear it — is
[../runtime/handler-topology.md](../runtime/handler-topology.md).
