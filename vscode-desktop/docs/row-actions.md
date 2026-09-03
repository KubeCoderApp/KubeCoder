# The environment row's verbs

What the row offers, when, and the mechanism that decides it. The row's presentation — label, icon,
hover — is [environment-rows.md](environment-rows.md).

## The mechanism: a `contextValue` of tokens

The host decides which buttons a row shows, off the row's `contextValue`: a **kind marker** plus one
**token per verb the row offers**. Each menu entry's `when` clause matches the marker and, where the
verb is conditional, its token. A token that is absent takes its button off the row — silently, with
no disabled ghost button and no explanatory row.

`lib/views.ts` builds those clauses from the same token names `lib/env-actions.ts` emits, so the
manifest and the row cannot drift apart. Tokens are word characters and the clauses are `\b`-bounded,
so `start` never matches inside `restart`. `test/manifest.test.ts` runs the **host's own match** —
each entry's `when` parsed out of the raw manifest, run against the value the row really emits — and
asserts the resulting button set per status against a table written out. Pinning a clause to the
function that wrote it is not enough: a wrong clause propagates identically into both.

The environment view holds two kinds of row, so each kind carries its own marker
(`kubecoderEnvironment`, `kubecoderSession`). That is what keeps an environment's buttons off its
children and its children's off it. A row that should carry no verb at all carries its **kind marker
alone**, which leaves every `when` clause unmatched: that is how a lingering session row ends up
button-less ([sessions.md](sessions.md)).

**Group name is the whole visible/context-menu split.** The host draws row buttons for the
`inline` group and for nothing else — that group becomes an action bar, which has no overflow
machinery — so **a tree row grows no overflow button, at any group name**. `9_environment` is
reached by right-click, or Shift+F10, and by nothing else. So Kill and Retry are visible by
construction, and the four context-menu verbs carry no icon — a context-menu entry renders as a
word and an icon there is never drawn.

## Button order

Inline slots are reserved by number, left to right; a gap is a reservation:

| Slot | Button |
| --- | --- |
| 1–2 | the **SSH** pair — open in this window, open in a new window |
| 3–4 | the **tunnel** pair — the same two icons, told apart by their titles |
| 5–6 | the **lifecycle slot** — one button, except on `error`, where it is two |
| 7 | **Create session** — the sparkle |
| 8 | **Open Files over SMB** — the folder |

**Restart, Reset, Delete and Rename take no slot.** They are the `9_environment` group, so the
row's right-click menu is their only route; there is no button to place.

The two open pairs are [open-transports.md](open-transports.md); create-session is
[sessions.md](sessions.md).

## Status decides what the row offers (D232)

**A verb the environment's status cannot take is absent from the row, not offered and refused after
the press.** Every conditional verb carries a status gate: the lifecycle slot below; create-session
and the Samba folder on `running` alone; both open pairs on `running` alone
([open-transports.md](open-transports.md)); and the four context-menu verbs one gate each.

For those four the gate is the **bot's own**, verb for verb, so the fleet's two surfaces offer the
same verb at the same status. The alternative — each surface reading for itself which calls the
controller happens to answer `409` to — is two readings of one rule, and they drift.

## The lifecycle slot

One slot following the environment's `status`, carrying one button in every state but `error`:

| `status` | The slot offers | Why |
| --- | --- | --- |
| `running` | **Stop** | the graceful path, the common case |
| `stopped` | **Start** | |
| `error` | **Retry** *and* **Kill** | the one two-button state. Retry is the recovery; Kill is for the errored environment whose pod is still up, which is exactly what Kill exists for. The bot pairs them here too, and Kill is not in the context menu, so dropping it would lose the verb outright |
| `provisioning`, `starting` | **Kill** | the operator-triggered zero-grace escape for a bring-up that will not converge; there is nothing else useful to offer mid-transition |
| `stopping` | **Kill** | the state a graceful Stop cannot clear is exactly what Kill exists for |
| `deleting` | nothing | the environment is on its way out; the slot renders inert rather than moving |

Two rules bind that table rather than sitting inside it:

- **Retry is a label, not a route.** The controller has none: the bot's Retry posts `start`, and so
  does this button. Two commands, one route; the title is the only difference.
- **Kill and Retry are never in the context menu.** They are in the slot's own space precisely so
  they are visible, which is what keeps the strip narrow rather than four buttons wide.

## The context menu is gated, verb for verb as the bot is

Restart, Reset, Delete and Rename each ride a token of their own. The gate is the bot's own
env-detail keyboards ([button-rows.md](../../bot/docs/ux/button-rows.md)):

| Verb | Offered on | Why |
| --- | --- | --- |
| **Restart** | `running` | the controller refuses it at any other status |
| **Reset** | `stopped` | the controller refuses the wipe-and-rebuild unless the environment is stopped |
| **Delete** | every status but `stopping` | a stopping environment is on its way to `stopped`, where Delete lives; deleting mid-stop is a needless race |
| **Rename** | every status but `deleting` | an environment on its way out has nothing left to name |

So a `deleting` row offers Delete alone — re-triggering the teardown — and a `stopping` row Rename
alone.

## A press is re-checked against the fleet as it stands

The element the host hands a command is the row **as it was rendered**, and its contents move under
the operator's cursor as state arrives on the stream. So every verb re-reads the environment from
the store before acting — a row whose environment has left the fleet says that instead of calling —
and a **lifecycle** verb re-checks the slot on top of that: a Stop that lands after the environment
already stopped says so rather than failing on a `409`. The four context-menu verbs re-read and no
more; a press that outran the state reaches the controller, and the answer is reported.

## Confirmations

Kill, Restart, Reset and Delete confirm through a modal warning dialog. The copy states what **that
verb** destroys, in the same facts the bot's confirmations state; the verb's own word is both the
headline's and the affirmative button's, because a modal's other button is Cancel, drawn by the
host, so the pair reads as the question and its answer.

Reset's copy deliberately omits the shared-home line: reset never touches the shared home, and
mentioning it would only add noise.

Stop, Start, Retry and Rename do **not** confirm — the first three are the ordinary path and cost
nothing unrecoverable, and a rename is metadata. Rename is an input box seeded with the current
name that sends what was typed; the three naming rules are the controller's and the extension only
relays refusals.

A `delete` the controller answers `not-found` is **silence** — the environment was already gone.
Every other refusal is reported.

## Open Files over SMB

The folder button is on a row under three gates, the same three the bot's card runs for its SMB
line: the deployment composes the Samba sidecar, the environment is `running`, and its DNS name is
populated.

The share is fixed at `/work` and carries no username — the share is authenticated and the client
prompts for the account, so baking one in only makes the path wrong for everyone else. Both
platforms hand a URL to the desktop's own external opener; what differs is the form of the path,
and whether anything runs before the open:

| Platform | The URL the opener takes | Before the open |
| --- | --- | --- |
| Windows | `file://<dnsName>/work`, which *is* the UNC path `\\<dnsName>\work` | the UNC path is read — a read that did not reach the share opens nothing |
| everything else | `smb://<dnsName>/work` — gvfs's and KIO's scheme | nothing |

The platform is branched on **once**, in `sambaTarget`, which answers the URL and — on Windows
alone — the UNC path beside it. Carrying that path *is* "probe first": what the press branches on
afterwards is the path's presence, never the platform again, and off Windows there is nothing to
read and nothing probes.

### Why Windows is probed (D249)

**The opener reports nothing about a share it failed to bind.** `openExternal` resolves `true`
either way, because the failure is caught and drawn by VS Code's own main process, as its own
message box. None of that reaches the extension, so it cannot be trapped where the press is, and a
share the machine has not authenticated to is legible only to something that looks *before* opening.
The other half is that the `file:` URL does open a share the machine has already authenticated to —
with the probe in front of it, the unauthenticated case never reaches the opener at all.

The probe is a **directory read** of the UNC path — `opendir` and an immediate close, because
reachability is the whole question and a share's entries are never wanted. It comes to one of four
answers: reachable, failed, timed out, or cancelled. Only the first opens anything.

### A probe that did not reach the share

**Nothing opens.** What the operator gets instead is a warning that names the path, says to open
Explorer and paste it into the address bar, and carries one `Copy path` button that puts the UNC
path on the clipboard — the route into the share that works by hand. A dismissed message copies
nothing.

**Failures are not classified.** Which error code means "reachable but not authenticated" is not
established here, so every one of the three gets the same instructions and they differ only in what
they say about the wait: a failed read carries the operating system's own code as-is, the ceiling
says how long it waited, and a cancel says the share was still connecting and carries no code at
all.

### The wait is bounded twice and visible once

A probe still pending after `SHARE_PROBE_NOTICE_MS` (2 s) raises a **cancellable** progress
notification titled `KubeCoder: connecting to <uncPath>`. A share that answers promptly opens with
nothing on screen at all: the notice belongs to a wait, not to the press. The ceiling is
`SHARE_PROBE_CEILING_MS` (60 s) — armed inside the notice for the remainder of it, so it still
falls a full ceiling after the press — and it is that generous because an unauthenticated share
sits unanswered for a long time before Windows admits it. A probe that answers while the notice is
up dismisses it and opens; a cancel ends the press with the copy-path message.

**The read itself is never cancelled**: Node offers no abort for it, so a probe the ceiling or the
operator ended is left to settle on its own and its answer is dropped — a share that turns up after
the cancel opens nothing.

The opener's own answer is still read on both platforms and a `false` reported, though a share it
reached and could not bind is never one of them — that is what the probe is in front of. What the
file manager then draws is host behaviour the suite cannot reach ([testing.md](testing.md)).

## Creating an environment

The `+` in the environment view's title runs a QuickPick seeded from the controller's recent-repo
list, refining through the repo search as the operator types, confirmed with a modal.

- **Every row carries `alwaysShow`.** The QuickPick filters labels against the typed text by
  default, which is a second and different match over an answer the controller already ranked. The
  flag is what keeps the controller's ranking intact.
- **A row shows `owner/Name` and nothing beside it.** A repository's GitHub description is text no
  query reaches, and the recent list carries none at all, so showing one would decorate half the
  rows with a fact explaining no match.
- **A keystroke waits out a 250 ms gap, and every read supersedes the one before it.** The search
  route enumerates GitHub live per request and is never cached. A blank or whitespace box asks for
  the recent list rather than a blank query, which matches nothing at all.
- **An empty answer and a refusal are rows, not popups** — the operator is looking at the picker. A
  notice row carries no repository, which is what makes accepting one leave the picker open.

## The environment view's title

The title carries three actions: the `+`, the help icon beside it, and the collapse-all the host
draws for a tree view that asked for it. Only the first two are contributed; each carries an explicit
`@` ordinal on the `navigation` group, which is what fixes help to the right of `+` — the host sorts
on that ordinal and falls back to comparing titles where one carries none, so an unordinalled pair
would land in whatever order their titles happen to sort.

The `+` and its palette entry are both gated on a ready credential — a verb that cannot work is not
offered. **Help is gated by neither**, and deliberately: it needs no credential and no fleet, and the
operator who cannot enroll is exactly the one reaching for the manual.

Help opens the manual on the **controller's own origin** — the `kubecoderDesktop.controllerUrl`
setting plus `/help/`, read through the same origin reader every controller call uses. There is no
help-URL setting: one pod serves the manual and the REST API behind one ingress
([controller-ingress.md](../../docs/platform/controller-ingress.md)), so a window pointed at another
controller gets that controller's manual rather than a stale address. A controller setting that is
empty or unreadable reports that rather than opening anything, and a desktop that refuses the URL is
reported too — this button is the only place the manual's address is on screen.
