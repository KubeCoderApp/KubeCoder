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
(`kubecoderEnvironment`, `kubecoderSession`, `kubecoderNotice`). That is what keeps an
environment's buttons off its children and its children's off it; a notice row takes no clause at
all, so it can carry no verb by construction.

**Group name is the whole visible/overflow split.** `inline` is the row's button strip;
`9_environment` is the `…` menu. So Kill and Retry are visible by construction, and the four
overflow verbs carry no icon — a context-menu entry renders as a word and an icon there is never
drawn.

## Button order

Inline slots are reserved by number, left to right; a gap is a reservation:

| Slot | Button |
| --- | --- |
| 1–2 | the **SSH** pair — open in this window, open in a new window |
| 3–4 | the **tunnel** pair — the same two icons, told apart by their titles |
| 5–6 | the **lifecycle slot** — one button, except on `error`, where it is two |
| 7 | **Create session** — the sparkle |
| 8 | **Open Files over SMB** — the folder |
| `…` | **Restart, Reset, Delete, Rename** |

The two open pairs are [open-transports.md](open-transports.md); create-session is
[sessions.md](sessions.md).

## The lifecycle slot

One slot following the environment's `status`, carrying one button in every state but `error`:

| `status` | The slot offers | Why |
| --- | --- | --- |
| `running` | **Stop** | the graceful path, the common case |
| `stopped` | **Start** | |
| `error` | **Retry** *and* **Kill** | the one two-button state. Retry is the recovery; Kill is for the errored environment whose pod is still up, which is exactly what Kill exists for. The bot pairs them here too, and Kill is not in the overflow, so dropping it would lose the verb outright |
| `provisioning`, `starting` | **Kill** | the operator-triggered zero-grace escape for a bring-up that will not converge; there is nothing else useful to offer mid-transition |
| `stopping` | **Kill** | the state a graceful Stop cannot clear is exactly what Kill exists for |
| `deleting` | nothing | the environment is on its way out; the slot renders inert rather than moving |

Two rules bind that table rather than sitting inside it:

- **Retry is a label, not a route.** The controller has none: the bot's Retry posts `start`, and so
  does this button. Two commands, one route; the title is the only difference.
- **Kill and Retry are never in the overflow.** They are in the slot's own space precisely so they
  are visible, which is what keeps the strip narrow rather than four buttons wide.

## The overflow is ungated

Restart, Reset, Delete and Rename are offered on **every** status, including transitional ones, and
the controller's refusal is what says no. Only the slot is gated. The mechanism for narrowing this
is already here — a per-verb token and a per-verb clause — if the ungated reading ever reads wrong.

## A press is re-checked against the fleet as it stands

The element the host hands a command is the row **as it was rendered**, and the slot's contents move
under the operator's cursor as state arrives on the stream. So every verb re-reads the environment
from the store and re-checks its slot before acting: a Stop that lands after the environment already
stopped says so rather than failing on a `409`, and a row whose environment has left the fleet says
that instead.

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

The folder button is on a row under three gates, the same three the hover's SMB line runs, so the
button and the line that names the share appear together: the deployment composes the Samba
sidecar, the environment is `running`, and its DNS name is populated.

The share is fixed at `/work` and the URI carries no username — the share is authenticated and the
client prompts for the account, so baking one in only makes the path wrong for everyone else. The
form follows the platform, handed to the host's external opener:

| Platform | URI |
| --- | --- |
| Windows | `file://<dnsName>/work` — which *is* `\\<dnsName>\work` |
| everything else | `smb://<dnsName>/work` — gvfs's and KIO's scheme, through the desktop's URL handler |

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

The title carries exactly two actions: the `+`, and the collapse-all the host draws for a tree view
that asked for it. The `+` and its palette entry are both gated on a ready credential — a verb that
cannot work is not offered.
