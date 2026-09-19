# Inline button-row shaping

How inline-keyboard rows are laid out. There is **no generic row-builder and no runtime guard** — rows
are assembled per case as literal `list[list[InlineKeyboardButton]]`, and the shaping below is a
convention, not code; each rule says what a test sweeps. The primitives are `button()` (a callback
button), `url_button()` (an `http(s)` link button), and the `cb()` / `cb2()` data builders
([../runtime/callback-data.md](../runtime/callback-data.md)).

## Two buttons to a row

**No inline row holds more than two buttons.** The limit binds every inline keyboard the bot
renders — the env card, the lists, the prompts and the broadcasts alike: controls sit in pairs, and a
keyboard with more controls than one pair grows another row rather than widening one. That is why
the active env list ends on `[Create, Stopped]` / `[« Back]` and not on a three-button row. The
action bar is a reply keyboard, not an inline one, and keeps its own one-row shape
([navigation.md](navigation.md)). No test sweeps the limit across keyboards.

## The env-detail keyboards

`_detail_buttons(env)` returns one keyboard per env status. Every non-`deleting` status carries a
**Rename** control — the display name is metadata, editable whether the env is running or stopped;
the rest of each keyboard trades on what that env can recover to.

| Status                  | Rows                                                                    |
| ----------------------- | ----------------------------------------------------------------------- |
| running, both entries   | `[Open, tunnel]` / `[Stop, Delete]` / `[Restart, Rename]` / `[Sessions, « Back]` |
| running, one entry      | `[entry, Sessions]` / `[Stop, Delete]` / `[Restart, Rename]` / `[« Back]` |
| running, neither entry  | `[Stop, Delete]` / `[Restart, Rename]` / `[Sessions, « Back]`           |
| stopped                 | `[Start, Delete]` / `[Reset, Rename]` / `[« Back]`                      |
| error                   | `[Retry, Kill]` / `[Delete, Rename]` / `[« Back]`                       |
| stopping                | `[Kill, Rename]` / `[« Back]` — no Delete                               |
| deleting                | `[Delete, « Back]` — no Kill, no Rename                                 |
| provisioning / starting | `[Kill, Delete]` / `[Rename, « Back]`                                   |

The two **entry** controls — the ways *into* the env — are each conditional, which is what the three
`running` rows are. The **Open** control is the ssh transport's and renders only while
`capabilities.sshd.url` is surfaced, the link the controller projects exactly while the in-pod sshd
is running; it is a URL button on that https redirect, with no callback and no start/stop, because
the transport has no lifecycle to drive. The tunnel control is dynamic and renders only where the
deployment composes a tunnel — see [tunnel.md](tunnel.md).

So the non-back controls run **five to seven**, and rule 2 below reads off that count: with both
entries the pair takes the top row and Sessions moves down beside `« Back`; with one, that entry
pairs with Sessions and the back control takes its lone row; with neither, Sessions rides the bottom
row beside `« Back` again.

**Kill** (force-remove the pod) is the recovery control, offered on two kinds of env. A *stuck* one:
every transitional state keeps an escape hatch so a stuck env stays recoverable from the bot. And an
*errored* one: Reset — the repair for the wrecked checkout that typically caused the error — is
refused unless the env is `stopped`, so `error` offers Kill as the route there. The controller takes a
Kill from any env not being deleted; it sets the desired op to *stop* and force-removes the pod, and
under that op the env reads `stopped` as soon as the pod is gone, with the recorded error not holding
it back — and the Kill **drops** that error as it goes, so the env lands on `stopped` reading clean
rather than still carrying the failure it was killed out of. A failed bring-up left no pod, so Kill
lands it on `stopped` at once; an env that errored on a dead pod passes briefly through `stopping`
while the force-deleted pod goes. Either way it reaches `stopped`, where Reset is offered.

The two omissions are as deliberate as the additions. A `stopping` env is already on its way to
`stopped`, where Delete lives, so offering Delete there would only invite a needless race. A
`deleting` env gets Delete (re-trigger teardown) but no Kill, because the controller `409`s a Kill
while a delete is in flight — the bot never offers a control that would be refused.

Delete and Kill always route through their confirm dialogs, never an immediate action; Rename opens a
free-text capture. Both are in [confirmations.md](confirmations.md).

## The two shaping rules

1. **At most one single-button row.** No env-detail keyboard may hold more than one row containing a
   single button; a control that would otherwise stand alone is paired with another instead. That is
   why `deleting` is `[Delete, « Back]` on one row rather than two lone rows.

2. **Back pairs with the bottom row where it can.** The back control rides the bottom row beside
   another control when the keyboard's non-back controls come in an **odd** count, and otherwise takes
   a lone bottom row. So `provisioning` / `starting` (Kill, Delete, Rename — three) pair
   `[Rename, « Back]`, as does a `running` env carrying both entry controls (seven) or neither
   (five), while a `running` env carrying exactly one (six), `stopped`, `stopping` and `error` leave
   the back control on the one allowed lone row.

The rules fix the row *shape*, not which buttons pair up. `error` is `[Retry, Kill]` /
`[Delete, Rename]` because that groups the two recovery controls above the two housekeeping ones — a
choice, not a derivation.

The invariant is asserted as a *rule* only for env-detail keyboards; a test iterates every status.
Every other keyboard below is exempt from that sweep. The session detail is nonetheless laid out to
the same rules by hand: its one non-back control is an odd count, so rule 2 pairs the back control
with it and the keyboard is a single `[Stop, « Back]` row, pinned by its own test. The Sessions
list's bottom rows are the one shape neither derived from the rules nor swept by them: they are the
operator's own placement of `Headless (n)` beside the back control.

## Refresh is for what the stream does not push

A view push-updated in place from the fleet stream
([../runtime/event-rendering.md](../runtime/event-rendering.md)) carries **no manual Refresh button**:
the frames fire on any change it renders, which is exactly what a Refresh would have been for, so one
would be redundant chrome. That covers the env detail, whose `state` frames fire on any projected
change, the **Sessions** and **Headless** screens, whose `sessions` frames carry the env's whole
session set, and the **Timers** list and a timer's detail, whose `timer` frames carry the whole timer
([../runtime/timers.md](../runtime/timers.md)). The **Clients** list is the one that still carries a
Refresh, because nothing pushes it.

The session **detail** carries none either, for a different reason: it renders from the row a list
stashed, so refreshing it would mean re-resolving against a list it does not own. The client detail is
the same shape, and a confirmed Revoke re-lists for the same reason.

## The other keyboards

- **Home hub** (`home`): the five routes the action bar has no slot for —
  `[Create, Environments]` / `[Timers, Capacity]` / `[Clients]`, Timers between Environments and
  Capacity as the desktop's views are. It carries no `« Back`: it *is* the top level the four
  screens below back out to ([navigation.md](navigation.md)).
- **Timers list** (`timers_view`): one single-button row per timer of every project, labelled
  `{icon} {title} · {repo} · {next}` and in next-run order
  ([../runtime/timers.md](../runtime/timers.md)), then `[« Back]` to Home. The text is
  `Timers (n)`, or "No timers" over "No project has a timer." with the `« Back` alone.
- **Timer detail** (`timer_detail`): `[Run now, Delete]` / `[« Back]` to the Timers list, every
  control carrying the row's address on. There is no create control anywhere on the Timers screens:
  a prompt is not authored on a phone.
- **Env list** (`env_list`), one of two lists ([navigation.md](navigation.md), D273): one button per
  env on it labelled `{icon} {display label} · {status}` — the icon being `_env_icon`, the same one
  that env's card header carries ([status-formatting.md](status-formatting.md)). The **active** list
  is headed `Environments (n)` and ends on `[Create, Stopped]` / `[« Back]`, the two-button limit
  putting the back control on a row of its own. The **Stopped** list is headed
  `Stopped environments (n)` and ends on `[« Back]` to the active list, and its rows carry `es:`
  rather than `e:`. With no env on a list, the text says "No active environments." or "No stopped
  environments." over those same bottom rows. The text takes one more line, on either list,
  when the *fetch* behind the render withheld an env (D248)
  ([../runtime/event-rendering.md](../runtime/event-rendering.md)): under the header,
  `⚠️ Not shown:` and the withheld ids, sorted and `<code>`-wrapped, closing on "the next listing
  retries". It rides the empty branch too, where the empty text alone would hide envs that exist; an
  empty withheld set adds no byte. A withheld env is named in the text and not given a row — the
  render is handed its id, and an id is no projection to label a button with. The rows are ordered
  by the **visible name** — the display label the row itself shows, so a rename moves the env —
  through the contracts package's shared `visible_name_key`: case-insensitive, with runs of digits
  read as numbers (`env2` before `env10`), and the order a timer run picks a project's environments
  in ([shared-rules.md](../../../packages/kubecoder-contracts/docs/shared-rules.md)). The sort is in
  `render.py` and therefore covers both lists and every way in alike, and it replaces the
  controller's own list order. The key takes the **rendered label** rather than an `Environment`,
  which is what lets `/capacity`'s per-env rows sort by the same comparison: those rows hold a
  `CapacityEnvironment` joined to the handler's label map
  ([status-formatting.md](status-formatting.md)) — the handler builds it with the same
  `display_label`, so both screens compare the same strings — and a row missing from that map sorts
  as the `env_id` it falls back to. So the two screens read the same way round.
- **Repo picker** (`repo_picker`): one single-button row per candidate repo, then the shared
  `[« Back]` to the env list. An empty result set keeps that row alone and says "No matches — type a
  repo name to search."
- **Sessions list** (`sessions_view`): one single-button row per **interactive** session — labelled
  with that session's **title**, opening its detail — then the bottom rows, whose shape follows
  whether the env has headless sessions: `[Start new]` / `[Headless (n), « Back]` when it does, and
  `[Start new, « Back]` when it does not. Two titles
  that clamp to the same label would render identical rows, so `_session_row_labels` appends the
  session's **name** — ` (claude-2)` — to each colliding row, trimming the title to pay for it. The
  name is the discriminator because the worker allocates the lowest free `claude`, `claude-2`, … per
  env, so no two live sessions there share one — which is what makes a collided group's rows read
  apart. A row that collides with nothing keeps its bare title. The rows
  are ref-addressed against the list's own stash; Start new / Headless / « Back carry the env id
  inline. With no interactive sessions the rows drop and the body reads `Sessions (0)` over
  "No interactive sessions — start one below.", the bottom rows unchanged.
- **Headless screen** (`headless_sessions_view`): the same rows one screen across — one per
  **headless** session, same labels and same collision suffix — then `[« Back]` to the Sessions list.
  Its rows carry `h`-prefixed refs and index its own stash
  ([../runtime/callback-data.md](../runtime/callback-data.md)), which is what keeps the two screens'
  rows out of each other's lists. It renders empty rather than refusing — a pushed set can empty it
  under the operator — as `Headless (0)` over "No headless sessions."
- **Session detail** (`session_detail`): one row, `[Stop, « Back]`, the back control returning to the
  screen the row came from — the Headless screen for a headless ref, the Sessions list otherwise.
  Stop carries the same `<envtok>:<ref>` pair the row that opened the screen did, so
  the whole flow — row, detail, confirm, confirmed op — addresses one stashed session.
- **Launch-folder picker** (`launch_cwd_picker`): one single-button row per candidate, labelled with
  the candidate path **verbatim** (the controller already hands them over `/work`-relative), then
  `[« Back]` to the Sessions list.
- **Rename prompt** (`rename_prompt`): one row, `[Clear, « Back]`. It is a *capture*, not a confirm,
  so it carries no affirmative button.
- **Issues notification** (`issues_notification`): one single-button row, `Clean up`, and only while
  a cleanup is pending — once nothing is pending it re-renders to a terminal, button-less line. It
  carries **no env-nav button**: this is a fresh, untracked broadcast, and a `CB_ENV` control on it
  would re-track the env-detail card onto the notification and orphan the real one.
- **Clients list** (`clients_view`): one single-button row per named client, labelled
  `{name} · {source}` — the wire's own word for where its credential comes from, beside the name the
  way an env row carries its status, so which clients can be revoked is legible before the operator
  taps — then `[Refresh, « Back]`. With no clients the rows drop and the text says so over that
  pair.
- **Client detail** (`client_detail`): `[Revoke, « Back]` for a **minted** client, `[« Back]` alone
  for a chart-provisioned one — the controller would refuse a revoke there, so the copy says how it
  *is* revoked instead of offering a control that cannot work
  ([confirmations.md](confirmations.md)). Both controls carry the `<gentoken>:<index>` pair the row
  that opened the screen did, so row, detail, confirm and confirmed revoke all address one stashed
  client.
- **Enrollment prompt** (`enrollment_prompt`): one row, `[Approve, Deny]`, on a fresh untracked
  broadcast. Like the issues notification it carries **no env-nav button** — it names no env at all —
  and an answered prompt is edited into a button-less terminal.
- **The action bar** (`action_keyboard`) is a `ReplyKeyboardMarkup`, not an inline keyboard — see
  [navigation.md](navigation.md). It carries no `« Back` (it *is* the always-available top level) and
  no Help.

## Minimal emoji on buttons

The only glyphs allowed on a button label are the icon an env is shown with — the per-status
icons plus the warning triangle `_env_icon` raises in their place
([status-formatting.md](status-formatting.md)) — and the `«` in the back control. Every other label is
plain text — buttons read as words, not icon soup. A glyph allow-list test pins it, scanning a label
**character by character** against the characters of those icons, since an icon can be a base glyph
plus a variation selector and a whole-string allow-list would let the multi-code-point ones through
unchecked. The rule **extends to the reply-keyboard action-bar labels**, which are pinned alongside
the inline ones.
