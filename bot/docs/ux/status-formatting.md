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
{env_id}` with **no buttons**, so editing the tracked message clears its keyboard. Agent
notifications (`agent_notification`, event `agent.notification`) render the agent's message
**verbatim** — only the env-id scoping label is HTML-escaped, the agent's own markup is preserved —
with no decorative emoji and a single inline **Open** button (`CB_ENV`) that navigates to that env's
detail (slice 041, BT-06).

## The setup-failed Headlamp link

The advisory-setup section (`_setup_section`, `render.py`) has three forms — `Setup running: …`,
`Setup succeeded`, and the `Setup failed:` block (per failed step's command + output tail). On the
**failed branch only** — and **independent of `env.status`** (an advisory-setup failure does not kill
the pod, so a *running* env can carry a failed setup) — when `KUBECODER_HEADLAMP_LOGS_URL` is
configured the block ends with one `<a href>` body line, **Open in Headlamp**, deep-linking to the env
pod's container logs. The link is pure templating (D040): the configured opaque URL with its literal
`{env_id}` token replaced by the env id, HTML-escaped (mirroring the tunnel device-login line, see
[tunnel.md](tunnel.md)). It is a **body line, not a button**, so the env-detail keyboard shape is
unchanged across every status. Unset ⇒ no line, no error; the line is one short addition to the
already budget-clamped block, so the 4096 ceiling holds (slice 041, BT-09..BT-11).

## The status_reason rider

When the controller supplies a curated `status_reason`, it rides the **same header line** after the
word, joined by ` — ` (acceptance BT-03, slice 031). It is a short operator-facing phrase, clamped to
`_STATUS_REASON_BUDGET` (200 chars) with a visible `…` if it overflows. Absent → no rider, no empty
separator.

## Length budgets

Every free-string contributor to a message body is clamped to a per-field budget with a visible `…`
marker (`_clamp_escaped`, `render.py`) so the whole message stays under Telegram's ~4096-char limit
(acceptance BT-03/BT-04, slice 020; the same bound is reused for sync output in slice 023). The
status_reason rider above is one such field; the meta line, error detail, and setup steps each have
their own budget. Sync output is clone-only (slice 042), so it has a single per-path budget — there
is no per-outcome or per-reason budget — plus a cap on the number of repos listed.

## Other display formatting

- **Relative age.** Session last-activity is shown as a coarse, single-unit relative age — minutes /
  hours / days, `just now` for the most recent, and no trailing "ago" (acceptance BT-01, slice 020) —
  not an ISO timestamp.
- **Working directory.** A session's cwd is shown relative to `/work` (D087), so the operator sees
  `KubeCoder` rather than the absolute container path.

HTML escaping of operator-supplied values and link-preview suppression are message-rendering
mechanics shared by every view; they live in [conventions.md](../conventions.md).
