# Status formatting

How an env's status is rendered to the operator: the icon, the word, and the optional reason rider on
the env-detail header. The status is a **single header line** — `{icon} {Word}` — and nothing else;
there is no separate status line, so the icon and the word each appear exactly once (acceptance BT-04,
slice 013).

## The icon and word maps

Two tables in `render.py` drive it:

| Status       | Icon (`_STATUS_EMOJI`) | Word (`_STATUS_WORD`) |
| ------------ | ---------------------- | --------------------- |
| provisioning | 🛠️                     | Provisioning          |
| running      | ✅                     | Running               |
| stopping     | ⏳                     | Stopping…             |
| stopped      | ⏸️                     | Stopped               |
| starting     | ⏳                     | Starting…             |
| deleting     | 🗑️                     | Deleting…             |
| error        | ❌                     | Error                 |

Transient words carry a trailing `…`. An unknown status falls back to `•` for the icon and the raw
status value for the word.

## The header line

`env_detail` (`render.py`) builds `{icon} <b>{Word}</b>`. The **icon always comes from
`_STATUS_EMOJI`** for the env's current status. The **word** comes from the event that drove the edit
when there is one (see overrides below), otherwise from the synthesized `_STATUS_WORD`.

## The display label (name or env_id)

An env is named by its **display label** — its operator-set display name when one is set, else its
`env_id` (slice 052, BT-04). The fallback rule lives in exactly one place, `display_label(env)` /
`display_label_or(name, env_id)` in `render.py` (BT-08); every view that names an env routes through it,
so there is no inline `name or env_id` conditional scattered across the renderers. The label is the
**primary** label everywhere the env is named: the env list, the env-detail title, the
delete/reset/stop/kill confirms, the deleted line, the agent-notification scoping label, the sync
sub-views, and the capacity list.

On the **env-detail card** the bold title is the display label, and when a name is set the `env_id`
rides a **secondary identifier line** directly below it (it stays the Headlamp/kubectl handle); when no
name is set the label *is* the `env_id`, so that secondary line is suppressed rather than printing the
`env_id` twice. Callback routing and message tracking always key on the `env_id`, never the label —
renaming never changes the `env_id`.

Two sites hold only an `env_id`, not an `Environment`, so the handler resolves the label before
rendering: the confirm dialogs and sync sub-views **GET the env first** (a GET failure renders inline
via the refusal path, see [confirmations.md](confirmations.md)), and the capacity view is passed an
`env_id → label` map the handler builds from `list_environments` (a `CapacityEnvironment` carries no
name), falling back to `env_id` for any unmapped row. The two surface-② event payloads
(`environment.deleted`, `agent.notification`) now carry the name themselves, so those sites resolve the
label straight from the event.

## Event-driven word overrides

When a surface-② lifecycle event edits the message, the word can be more specific than the status
alone. `_EVENT_HEADER_WORD` (`events.py`) maps event type → word: `provisioning` → `Creating…`,
`ready` → `Ready`, `started` → `Resumed`, `stopped` → `Stopped`, `error` → `Failed`, `restarted` →
`Restarted`. The icon is **never** overridden by an event — so a `restarted` event still shows the
running ✅ beside the word `Restarted`, and the `ready`/`Resumed` distinction (both are the `running`
status) is carried by the word alone. The `« Creating…` word for a fresh direct create is passed in
from the handler. The canonical event → message mapping the bot renders to is the table in
`api/controller-events.md` (surface ②).

The terminal `deleted` line is rendered separately by `render.deleted` as `🗑️ <b>Deleted</b>
{label}` (the display label, slice 052) with **no buttons**, so editing the tracked message clears its
keyboard. Agent notifications (`agent_notification`, event `agent.notification`) render the agent's
message **verbatim** — only the scoping label (the display label) is HTML-escaped, the agent's own
markup is preserved — with no decorative emoji and a single inline **Open** button (`CB_ENV`, keyed on
the env_id) that navigates to that env's detail (slice 041, BT-06).

## The issues section — one renderer for every problem (D165)

Everything the card says is *wrong* with an env comes from one place: `Environment.issues`, the
env's single error/warning channel, rendered by `_issues_section` (`render.py`). There is no
per-mechanism block any more — the `Last restart: …` line (from `pod.restart`) and the `last_error`
line beside it are both gone, and the bot reads neither field.

An entry is **pure prose**: a severity, a title, an optional detail, an optional time. It carries no
`kind`, no id and no machine-readable discriminator, so **the renderer never branches on issue
identity** — there is nothing to switch on, and reconstructing one by string-matching titles would
defeat the point. Each entry is one line:

```
<b>{Error|Warning}:</b> {title} — {detail} (YYYY-MM-DD HH:MM UTC)
```

The severity is a **bold word, not a glyph**: the body carries no decorative emoji (the status
header is the one place an icon appears, BT-06), and a warning still has to be scannable on a card
whose header reads ✅ Running. The detail and the stamp are each dropped when absent — `detail`
omitted is a normal title-only entry, and `time` is set only for an entry *recorded* when it
happened, null for one re-derived on every read (a detection timestamp of "now" would be noise). A
present `time` is converted to UTC before formatting, so the stamp's `UTC` is true whatever offset
arrived on the wire.

Two consequences of the fold worth stating outright:

- **The section is not gated on `status`.** The `last_error` line only rendered under `error`;
  losing that gate is the *point*, because dead weight and pod restarts are warnings on a perfectly
  **running** env. A healthy env with a warning must show it.
- **`issues == []` renders nothing** — no section, no header, no empty-state line. That is the
  normal case, not an edge one.

Ordering is the controller's (every error precedes every warning), so the operator reads the fatal
thing first and a truncated card drops only the least severe entries. The section carries its own
ceiling — see the budget section below.

The same renderer produces the body of the proactive **issues notification** (`issues_notification`,
posted on `environment.started` with a cleanup pending). Its one `Clean up` control and the reason
it carries no env-nav button are in [confirmations.md](confirmations.md).

## The setup-failed Headlamp link

The advisory-setup section (`_setup_section`, `render.py`) has three forms — `Setup running: …`,
`Setup succeeded`, and the `Setup failed:` block (per failed step's command + output tail). On the
**failed branch only** — and **independent of `env.status`** (an advisory-setup failure does not kill
the pod, so a *running* env can carry a failed setup) — when the env snapshot carries a `logsUrl` the
block ends with one `<a href>` body line, **Open in Headlamp**, deep-linking to the env pod's
container logs. It is a **body line, not a button**, so the env-detail keyboard shape is unchanged
across every status. Null `logsUrl` ⇒ no line, no error (slice 041, BT-09..BT-11).

**The bot holds no URL and builds none.** `Environment.logsUrl` is the *controller's* short redirect
link — `<externalBaseUrl>/logs/<envId>`, which 307s to the operator's real Headlamp deep link (D171)
— derived by the controller and surfaced on the snapshot the way the tunnel `url` is. `render.py`
takes it verbatim and HTML-escapes it (mirroring the tunnel device-login line, see
[tunnel.md](tunnel.md)); it performs **no `{env_id}` substitution**, and there is no bot-side config
knob (the former `KUBECODER_HEADLAMP_LOGS_URL` is deleted). That is what makes the link
unmisconfigurable from here: the one operator-set value in the system is the controller's
`headlampLogsUrl`, and the controller nulls `logsUrl` exactly when its own route would 404, so the
bot's "render it iff present" rule cannot show a dead link. This is D040 in its strict form — the bot
renders what it is handed.

The link is still an unvalidated string off the wire, so it stays bounded like every other free
string in the body (slice 085): a rendered line longer than `_HEADLAMP_LINK_BUDGET` is dropped whole
— a clamped `href` would be a dead link, not a shorter one — and on the failed-*steps* branch a line
that does render is charged to the setup section's own ceiling rather than appended on top of it.
See the budget section below.

## The samba /work share line

When the deployment composes the Samba sidecar into env pods, each pod serves its `/work` over
authenticated SMB, and the env-detail body carries one copyable `<code>` line for it: `Files (SMB):
\\<dns_name>\work` (`_samba_line`, `render.py`) — the Windows UNC form. It is **body text, not a
button** — a UNC path is not a tappable Telegram URL, exactly like the non-URL L4 port links and
like the `smb://` form it replaced (slice 085). It carries **no username**: the share is
authenticated, but the client asks for the account, so baking one operator's name into a copyable
path only makes it wrong for anyone else. The share name (`work`) is hard-coded and the default
`:445` port is omitted; the `<dns_name>` is the env's existing `endpoints.dns_name`, HTML-escaped.

Three gates, all required. **`capabilities.samba.enabled`** (D170) is the deployment-wide signal
that the controller composed the sidecar at all — with samba absent fleet-wide the line is **absent
rather than dead**. D170 has consumers apply their own gates on top of it (it means *composed*, not
*up*), and this one keeps both of its older ones: the env must be **`running`** (the share is
reachable only while the pod is up) **and `dns_name` populated (non-empty)** — a non-running env, or
a just-started running env whose DNS name is not yet set, shows no line rather than a broken/half
path (slice 069).

## The status_reason rider

When the controller supplies a curated `status_reason`, it rides the **same header line** after the
word, joined by ` — ` (acceptance BT-03, slice 031). It is a short operator-facing phrase, clamped to
`_STATUS_REASON_BUDGET` (200 chars) with a visible `…` if it overflows. Absent → no rider, no empty
separator.

## Length budgets

Every free-string contributor to a message body is clamped to a per-field budget with a visible `…`
marker (`_clamp_escaped`, `render.py`) so the whole message stays under Telegram's ~4096-char limit
(acceptance BT-03/BT-04, slice 020; the same bound is reused for sync output in slice 023). The
status_reason rider above is one such field; the meta line, each issue's title and detail, and the
setup steps each have their own budget. Sync output is clone-only (slice 042), so it has a single
per-path budget — there is no per-outcome or per-reason budget — plus a cap on the number of repos
listed.

The env-detail **port-links** section (`_port_links`, `render.py`) is likewise bounded (slice 072,
R5): the manifest can expose arbitrarily many app + service ports and each link's label/url are free
strings, so — mirroring the sync-repo cap — each line's label + url are clamped and at most
`_PORT_LINKS_CAP` ports are listed, with the rest summarized as a single `… and N more` tail. The
section renders on a **`running`** env only (like the samba line — R4's "dump on ready": the ports
are reachable only while the pod is up). For the whole-message guarantee to hold the setup section
must be a *true* rendered-length ceiling, so its budget loop counts each step line's inter-line
newline (a flood of tiny failed steps otherwise overshoots the ceiling by ~one char per step); so a
manifest-rich env at full budget stays renderable (measured by `test_env_detail_worst_case_*`).

**The two branches used to be mutually exclusive, and are not any more.** The error line rendered
only in `error` and the port section only in `running`, so neither ever paid for the other, and the
budget was reconciled as two independent tips. D165 ended that: the issues section is **not gated
on status at all**, so the running branch now carries the port links, the samba line *and* the
issues. Added on top, that takes the running branch to **4188** rendered chars — unsendable.

So the issues section is charged **off the setup ceiling**, exactly as the *Open in Headlamp*
deep-link already was (slice 085; the link used to be appended on top of the setup budget, which
took the error branch to 4205). `_setup_section` subtracts both costs from its step ceiling:
however long the surfaced link and the env's issues run, it is the **failed steps** that give way,
never the 4096 limit. The setup section is the elastic contributor; the issues are the operator's
actual signal.

The guards pin the three link shapes the renderer can produce, all **non-vacuous** (the link *is*
rendered where one is passed), against a setup section packed to its ceiling, an issue list flooded
past its own, and every per-field cap maxed: the longest link `_headlamp_link` will ever emit — one
sized exactly at `_HEADLAMP_LINK_BUDGET`, since anything past it is dropped whole — rendering at
**3087** (error) and **3613** (running); the realistic minted link at **3075** and **3601**; and no
link at all at **3086** and **3612**. The branch *maxima*, swept across link lengths, setup-step
shapes and issue-list shapes, are **3087** and **3613** — reachable with a link and without one
alike, so a link still never *raises* the bound.

## Other display formatting

- **Relative age.** Session last-activity is shown as a coarse, single-unit relative age — minutes /
  hours / days, `just now` for the most recent, and no trailing "ago" (acceptance BT-01, slice 020) —
  not an ISO timestamp.
- **Working directory.** A session's cwd is shown relative to `/work` (D087), so the operator sees
  `KubeCoder` rather than the absolute container path.
- **Capacity memory units.** The capacity view (`capacity_view`, `render.py`) renders **every**
  memory figure — allocatable, running total, available, and each env's limit — in a uniform `Gi`
  to one decimal via `_to_gi` (slice 072, R10). The controller's figures are free-form k8s quantity
  strings in mixed units (`Ki`/`Mi`/`Gi`/bare bytes), so the bot normalises them in the render layer
  rather than showing mixed units; an unparseable quantity degrades to its verbatim string rather
  than crashing the view.

HTML escaping of operator-supplied values and link-preview suppression are message-rendering
mechanics shared by every view; they live in [conventions.md](../conventions.md).
