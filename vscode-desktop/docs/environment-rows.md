# The environment row

What one environment shows in the tree beyond its label. The verbs the row offers are the other
half of the same row — [row-actions.md](row-actions.md).

## Label, and nothing beside it

The label is the environment's name where one is set, else its env-id — the fleet-wide rule the bot
follows too. The row carries **no `description` text**: the icon and the hover are what say
everything else, so a row never reads `setup failed` beside its name.

`item.id` is the **env-id**. That is the row-stability mechanism: every change rebuilds the tree
and a `state` frame replaces the element object, so without a stable id the host would lose
selection and expansion on every frame. Session rows share this id space and are composed so they
cannot collide ([sessions.md](sessions.md)).

## The status icon

One icon per status, tinted from the theme's chart colours:

| `status` | icon | colour |
| --- | --- | --- |
| `provisioning` | `tools` | `charts.blue` |
| `starting` | `play-circle` | `charts.blue` |
| `running` | `vm-running` | `charts.green` |
| `stopping` | `stop-circle` | `charts.blue` |
| `stopped` | `vm-outline` | `disabledForeground` |
| `deleting` | `trash` | `charts.blue` |
| `error` | `error` | `charts.red` |

**One override**: a `running` environment carrying a **warning** in its issues list takes
`warning`/`charts.yellow` instead — the bot's rule, so the row cannot read healthy while the hover
reports a problem. An `error`-severity entry does not displace it, and no other status is
displaced at all. Recovery mode is a hover rider, not an icon.

**One window-local state**: a `stopped` environment this window has sent a start for, which the
controller has not yet answered, spins — `loading~spin` in the stopped `disabledForeground`, since
the environment has not moved yet. The answer, accepted or refused, puts the status icon back, and
a stream frame moving the environment off `stopped` mid-press shows its new status's icon at once.
Only the environment view's rows read it: the capacity view's rows take the status-only icon.

The capacity view's per-environment rows reach the status-only icon through the same function, so
the environment and capacity views never draw one environment with two different icons.

## The hover

One `MarkdownString` per row, carrying the bot's environment card read as a **semantic** reference:
the same facts, under the same gates, in the same order.

    **<Status>** [· **Recovery mode**] [— <status reason>]
    **<label>**
    <env-id>                     (only when a name is set, so it is never printed twice)
    <repo> [· <ref>] · <profile>
    Managed by <client>          (only when a client manages the environment)
    <one line per issue>
    <the setup block, where the snapshot carries one>
    <port links>                 (running only — the ports are reachable only while the pod is up)
    [Open in Headlamp](…)        (iff the snapshot carries a logs link)

Four deliberate departures from the bot's card:

- **No SMB line.** The row carries a button that opens the share ([samba-open.md](samba-open.md)),
  so the hover does not repeat its address; the bot has no such button and keeps its line.
- **No length budgets anywhere.** Every clamp, cap and `… and N more` on the bot exists for
  Telegram's message ceiling; a hover has none.
- **The managing client.** A managed environment's hover names the client that manages it, the
  fact behind the row's [managed badge](#the-managed-badge); the bot's card carries no such line.
- **Headlamp is a card fact of its own.** The bot renders the logs link only inside its
  setup-failed block; here it renders whenever the snapshot carries one. The controller nulls that
  field exactly when its own route would `404`, so a null means no line rather than a dead link.

Issues are **not** gated on status: dead weight and a stale worker are warnings on a perfectly
running environment.

### The hover is not an icon-bearing string

`isTrusted` is off — the card carries no `command:` link — and, more importantly, the string is
**not** flagged `supportThemeIcons`.

That flag iconifies every `$(name)` in the value, and the value is built out of wire text. A setup
step's `echo $(date)` sits in a code span, where markdown has no escape at all — a backslash there
is a backslash — so no escaping fix reaches it. Dropping the flag is the guard. It costs the header
and issue glyphs, which is why severity and status are carried by their **words** instead.

**Nothing any hover in this extension renders may carry a `$(…)` glyph** while wire text shares the
string. That binds the session hover too.

### Escaping

`lib/rows.ts` holds the Markdown primitives all three row renderers build hovers out of, so the
escaping rules are one thing rather than three. Prose off the wire is escaped, link destinations
percent-encode what would otherwise end them early, and code spans and fences widen to hold a
backtick — so no command or tail can break out of its span. Lines are joined by markdown **hard
breaks** and bullets are a literal `•` rather than a list: a list needs block boundaries hard breaks
do not give.

## The synthetic `resourceUri`

Every environment row carries `kubecoder-env:/<envId>`. It addresses no file and nothing opens it:
it exists so a `FileDecorationProvider` has a resource to key on — the same mechanism git tints
Explorer rows with, so the marker reads as native.

A decoration provider is called for every resource in the workbench, so the **scheme** is what
tells this extension's rows from everything else's; the env-id is recovered by taking the leading
slash back off. Env-ids are DNS-label-safe, so nothing needs escaping either way.

There are **two** such schemes and one provider, `RowDecorations`, which branches on the scheme:
`kubecoder-env` carries the attached marker and the managed badge below, and `kubecoder-session` the
muted label a headless or lingering session row wears ([sessions.md](sessions.md)). A session row carries its URI **iff** it
is muted, and the decoration behind that scheme never varies — together that is what keeps the host's
per-URI decoration cache honest, since a row that stops being muted loses the URI rather than keeping
one whose decoration would have to change under it.

The marker itself — which environment this window is attached to — is
[open-transports.md](open-transports.md).

### The managed badge

A row whose environment a client manages (`managingClient`, `lib/env-list.ts`) carries the badge
`M`, and the tooltip `Managed by <client>`. On an attached managed row the badge is `●M` — a
decoration's badge holds at most two characters, which the pair is — and the two tooltips are
joined with ` · `. The colour stays the attached marker's alone, so a managed row this window is
not attached to carries the badge untinted. The provider reads the environment from the fleet store
under the row's env-id. The manager is fixed at create, so the decoration the host caches for the
row's URI never goes stale on its account.
