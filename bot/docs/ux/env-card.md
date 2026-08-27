# The env-detail card body

What `env_detail(env)` assembles, in order, and the rules that decide whether each section appears.
The header line and the display label are in [status-formatting.md](status-formatting.md); the
keyboard is in [button-rows.md](button-rows.md).

The card is composed from **the snapshot alone**. It takes no extra arguments beyond the optional
header word, so every call site is identical and there is nothing to configure per view.

1. **The status header**, plus its recovery-mode and `status_reason` riders when present.
2. **The bold display label**, and the `env_id` on a secondary line when a name is set.
3. **The meta line** — `repo · ref · profile`, each field clamped, the `ref` omitted when unset.
4. **The issues section** — always, when non-empty.
5. **The setup section** — when the snapshot carries a `setup` block.
6. **The port links** — on a `running` env only.
7. **The samba share line** — under three gates.
8. **The SSH target line** — under three of its own.

## The issues section — one renderer for every problem

Everything the card says is *wrong* with an env comes from one place: `Environment.issues`, the env's
single error/warning channel, rendered by `_issues_section`. There is no per-mechanism block, and the
bot reads no per-mechanism field. `Environment.mode` is not one: it is the env's own declared state
and it renders as a header rider ([status-formatting.md](status-formatting.md)), not as a section
here — the refusal that put the env in recovery arrives as an ordinary entry on this channel and is
rendered like every other.

An entry is **pure prose** — a severity, a title, an optional detail, an optional time. It carries no
`kind`, no id, and no machine-readable discriminator, so **the renderer never branches on issue
identity**; there is nothing to switch on, and reconstructing one by string-matching titles would
defeat the point of the channel. The only branches are on `severity` (the enum) and on the presence of
the two optional fields. Each entry is one line:

```
{❌|⚠️} <b>{Error|Warning}:</b> {title} — {detail} (YYYY-MM-DD HH:MM UTC)
```

The severity leads with **its own glyph and the bold word** — ❌ for an error, ⚠️ for a warning — so
an entry is scannable at a glance rather than only at a read. The ⚠️ is the same glyph the header
takes when a running env carries a warning ([status-formatting.md](status-formatting.md)), which is
what ties the triangle at the top of the card to the line explaining it. Those two are the only
glyphs the body carries: everything else in it is words. `detail` is dropped when absent (a
title-only entry is normal), and `time` is set
only for an entry *recorded* when it happened — a warning re-derived on every read has none, where a
detection stamp of "now" would be noise. A present `time` is converted to UTC before formatting, so
the `UTC` in the stamp is true whatever offset arrived on the wire.

Two properties are worth stating outright:

- **The section is not gated on `status`.** Dead weight and a stale worker are warnings on a perfectly
  *running* env, so a healthy env with a warning must show it.
- **`issues == []` renders nothing** — no section, no header, no empty-state line. That is the normal
  case, not an edge one.

Ordering is the controller's (every error precedes every warning), so the operator reads the fatal
thing first, and a card truncated by [length-budgets.md](length-budgets.md) drops only the least severe
entries.

## The setup section

`_setup_section` renders the worker's advisory setup status as body text, in one of three forms:

- **`Setup running: <command>`** whenever **any step is `running`**. The branch keys off per-step
  status, *not* `overall`: the worker continues through failures, so `overall` flips to `failed` the
  instant one step fails while later steps are still going.
- **`Setup succeeded`** once nothing is running and `overall` succeeded.
- **`Setup failed:`** followed by each failed step's command and, when present, its output tail as a
  `<pre>` block keeping the **end** (where the error lands).

On the **failed branch only**, and independent of `env.status` — an advisory-setup failure does not
kill the pod, so a *running* env can carry one — the block ends with one `<a href>` body line,
**Open in Headlamp**, deep-linking to the env pod's container logs. It is a **body line, not a
button**, so the keyboard shape is unchanged across every status.

**A failed setup reaches the card twice, deliberately.** The controller files the same fact on the
issues channel as a `warning`
([issues-channel.md](../../../controller/docs/state/issues-channel.md)), so a failing env carries a
generic entry naming the failed commands in the section above *and* this section's `Setup failed:`
block — and, on a `running` env, the header's ⚠️ in place of its ✅. Neither is suppressed for the
other: the entry exists because that channel is the only thing some consumers read, and dropping it
here would make the card the one surface that stops rendering an entry the channel carries. The two
divide the fact rather than repeat it — the entry names *which* commands failed and where to fix
them, this section carries *what they printed*.

**The bot holds no URL and builds none.** `Environment.logsUrl` is the controller's own short redirect
link, which 307s to the operator's real Headlamp deep link; the bot takes it verbatim and HTML-escapes
it, performs no `{env_id}` substitution, and has no config knob for it. That is what makes the link
unmisconfigurable from here: the controller nulls `logsUrl` exactly when its own route would 404, and
a null means no line at all. This is the adapter rule in its strict form — the bot renders what it is
handed.

The link is still an unvalidated string off the wire, so a rendered line longer than
`_HEADLAMP_LINK_BUDGET` is **dropped whole** rather than clamped: a truncated `href` would be a dead
link, not a shorter one.

## The port links

`_port_links` lists the env's exposed ports — the app ports plus each service's exposed ports. A URL
with an `http`/`https` scheme renders as an anchor; a bare `host:port` (the non-URL L4 types) prints as
`<code>` text, because it is not a tappable Telegram URL. A port with no URL at all prints its bare
`:port`.

The section renders on a **`running` env only** — the ports are reachable only while the pod is up.
Each line's label and url are clamped and the list is capped, with the remainder summarised as a single
`… and N more`.

## The samba `/work` share line

One copyable `<code>` line in the Windows UNC form `Files (SMB): \\<dns_name>\work`, built from the
env's existing `endpoints.dns_name`. Like the non-URL port links it is **body text, not a button** — a
UNC path is not a tappable Telegram URL. It carries **no username**: the share is authenticated, but
the client prompts for the account, so baking one operator's name into a copyable path only makes it
wrong for everyone else. The share name `work` is hard-coded and the default `:445` is omitted.

Three gates, all required:

1. **`capabilities.samba.enabled`** — the deployment-wide signal that the controller composed the
   Samba sidecar into env pods at all. With samba absent fleet-wide the line is *absent*, not dead.
2. **The env is `running`** — the share is reachable only while the pod is up.
3. **`dns_name` is populated** — a just-started env whose DNS name is not yet set would otherwise
   print a broken path.

The capability bit means *composed*, not *up*, which is why gates 2 and 3 sit on top of it rather than
being folded into it.

## The SSH target line

`SSH: <code>ssh ubuntu@<dns_name></code>` — the samba line's structural twin, and body text for the
same reason: a Telegram inline URL button takes only `http(s)`/`tg`, so an `ssh://` target is not
tappable ([tunnel.md](tunnel.md)). The **Open** button beside it carries the controller's https
redirect instead, which is a URL Telegram accepts ([button-rows.md](button-rows.md)).

Where it diverges from samba is the username, and deliberately: it bakes `ubuntu` in, because
[the transport accepts no other login](../../../docs/platform/ssh-transport.md) — there is no
per-operator account to get wrong.

Three gates, and the first is a different kind from samba's:

1. **`capabilities.sshd.url`** — not `.enabled`. The controller surfaces that link exactly while the
   in-pod sshd is *running*, so the gate says "reachable now", where samba's bit says "composed".
   Gating on `enabled` would print a command for an environment whose daemon is down.
2. **The env is `running`** — the pod has to be up for the target to resolve.
3. **`dns_name` is populated** — a blank host would print a command that goes nowhere.

The **Open** button is on gate 1 alone, so the card shows the button and the target together or
neither, and both move on the same projected sshd fields, which the change gate compares like any
other ([events.md](../../../controller/docs/surfaces/events.md)). Gates 2 and 3 are the line's own: the
`running` gate is also what keeps the error branch's
[length budget](length-budgets.md) free of it.

## The standalone issues notification

`issues_notification(env)` reuses `_issues_section` under the env's display label, in the same
`<b>{label}</b>` + body shape the agent notification uses. There is no bespoke per-mechanism copy, so
an issue's own prose is the operator's only route to what is wrong and what to do about it; an env with
nothing left to report renders `No outstanding issues.` rather than a bare label.

The one fact here that is not an issue is the env's **mode**, which takes the card's header slot —
its own bold line between the label and the body. This message names an environment too, and the bot
renders what it is handed rather than deciding which snapshots are allowed to be in recovery.

It carries exactly **one** control, `Clean up`, and only while `cleanup_pending` — so the post-cleanup
re-render is a terminal, button-less line. When it is posted and why it stays untracked are in
[../runtime/event-rendering.md](../runtime/event-rendering.md); why it has no confirm dialog is in
[confirmations.md](confirmations.md).

## The standalone restart broadcast

`restart_notification(env)` is the same `<b>{label}</b>` + body shape, one line long: `Restarted`,
extended to `Restarted: {reason} (exit {code})` when the snapshot's pod carries them. The reason is
the **raw Kubernetes token** the controller read off the pod (`OOMKilled`, `Evicted`, `Error`),
rendered as-is: it is a fact about the pod rather than a producer's curated prose, and it is the word
the operator would search for. The exit code is appended only when the pod reported one — an
involuntary termination need not carry one. The reason is escaped and clamped like every other free
string off the wire ([length-budgets.md](length-budgets.md)), the contract bounding neither field. The
renderer degrades to the bare word for a projection with no reason — or no `pod` at all, which is what
a stopped env projects — though the broadcast path never reaches that branch: a restart is announced
only when a reason is there to announce ([../runtime/fleet-view.md](../runtime/fleet-view.md)).

It carries exactly **one** control, `Open`, routing to that env's detail with the env id inline —
`agent_notification`'s shape, not the issues notification's. The hazard that keeps an env-nav button
off the issues notification is real here too: a tap re-points the env's tracking at this message
(latest wins per chat), so the env's later lifecycle edits land on the broadcast rather than on the
original card. It is **accepted** here rather than avoided, exactly as it already is on every agent
ping — a message the operator tapped to see the env is a reasonable place for that env's card to
live. When it is posted is in
[../runtime/event-rendering.md](../runtime/event-rendering.md); what makes an observed restart
announceable at all is [../runtime/fleet-view.md](../runtime/fleet-view.md).
