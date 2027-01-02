# The issues channel, controller side (D165)

`Environment.issues` is the env's one error/warning channel: everything the controller has to tell the
operator about an environment arrives on it, from any producer, in one shape. This doc is the
controller's half — who files onto it, how an entry is classified, when a stored entry clears, and the
invariants the projection holds. The **wire model** (`EnvIssue`, the always-present `[]`, prose-only
entries with no machine-readable discriminator) is
[the contracts' conventions](../../../packages/kubecoder-contracts/docs/conventions.md); the status
the channel explains is [status-derivation.md](status-derivation.md).

## `error` means the environment can't start

One demarcation classifies every entry, the same one `IssueSeverity` encodes: **`error` = this
environment can't start**, everything else is a `warning`. A bring-up step that failed fatally is
always an `error`, even though nothing is on fire yet, and a running, serving pod carries warnings
however unhappy the thing being reported — a stale worker, a broken manifest under the composition
it is still serving, a leftover clone.

**One `error` does ride a running pod**, and it reads as the demarcation rather than an exception to
it: an env in [recovery mode](../lifecycle/recovery-mode.md) is running, but the environment the
operator declared never started — nothing they wrote is in effect. The entry is derived from durable
declared state rather than from a symptom, which is what keeps it on the demarcation's right side.
The line runs against a running env whose file was broken *after* it was composed: that one is still
serving exactly what it was built from, so it carries a `warning`.

Severity is what every gate reads, never the shape of the list. `EnvMetadata.has_error` — an
`error`-severity entry exists — is **the** predicate for *"has this env recorded a failure"*, and
every gate that asks resolves through it: the status projection, the explaining-entry gate below, the
stuck detector, the departure gates, the roll's three sites, the on-success clear. Answering "the list
is non-empty" instead would change all of them at once — a warning-only env would derive `error`, lose
its curated bring-up rider, and stop being flagged when genuinely stuck. `EnvMetadata.latest_error` is
the companion the `status_reason` rider reads: the **most recently appended** error, so the newest
failure explains the env.

## Stored producers

These append to `EnvMetadata.issues`, the persisted list that says *what the env's last attempt has to
say about itself*. Entries are timed and project **as recorded** — severity and `time` pass through
untouched.

| Producer | Severity |
|---|---|
| a bring-up or teardown step that failed (`EnvironmentService._record_error`) | `error` |
| a `state/` or `work/` chown that could not be applied, naming the Start/Reset remedy | `warning` |
| a start that could not reserve a code-tunnel slot at the cap | `warning` |
| the [stuck-env pass](../lifecycle/stuck-env.md) | `error` |
| the [departure detector and the failed-pod recorder](../lifecycle/departure.md) | `error` |
| the [upgrade roll](../lifecycle/upgrade-roll.md) failing to recreate an env | `error` |
| the [poison-record repair](metadata-repair.md), whose reseeded record *is* one `error` entry | `error` |

**A `detail` is curated operator prose, or nothing at all**, on both halves of the channel.
Both prose fields are read off a card by the operator, and a recorded error's `detail` is
additionally promoted to the env's `status_reason` rider, so whatever a producer passes reaches the
chat on two surfaces. A `str(exc)` is right only where the exception is one this tree raises and
words for the operator — a `.kubecoder/config.yaml` whose message names what will not parse, a
catalog the deployment could not reach. The catch-all arms of bring-up and teardown catch an
httpx/Kubernetes repr instead, so they write **fixed prose of their own** — the state the
environment is left in, and the control that retries it (Start, Delete) — and leave what they caught
to the `logger.exception` beside them. A title-only entry stays a valid entry, and an env whose
newest error carries no detail rides no `status_reason` rather than one backfilled from the title;
no producer files one today.

**A `detail` is written to the budget it renders under, and it closes on the remedy.** Both surfaces
clamp it — the card entry at 400 rendered characters, the `status_reason` rider at 200 — and what the
clamp keeps is the opening **and** the closing, eliding the middle
([the bot's budgets](../../../bot/docs/ux/length-budgets.md)). So where a producer has something for
the operator to *do* — Start it, Kill then Start, fix the file — it says it in the **last** sentence,
the one that survives; and the fixed prose is held inside 400, so an ordinary entry renders with
nothing elided at all. Four producers interpolate a variable part nothing here caps — the recovery
refusal, the joined failed setup commands, the joined restarted tools with their causes, the joined
dead-weight repo names — and each holds a headroom for it. Past that headroom the middle gives way, so what the
operator loses on a long one is the variable part itself — which commands, which tools, which repos,
which refusal — never the instruction behind it. Every construction site is measured against the real
budgets by `bot/tests/test_issue_detail_budgets_crossapp.py`, which lives on the bot's side because only the
bot's suite can import both; a site added without a case there fails it.

## Live producers

These are re-derived by the projection on every read (`_assemble_issues`, `store.py`) and store
nothing. Their `time` is null — a detection timestamp of "now" on a value recomputed every read is
noise — and they self-clear: the moment the condition stops deriving, the entry stops being produced.

| Producer | Severity | Gate |
|---|---|---|
| [dead-weight repo copies](shared-repos.md) | `warning` | any status |
| an env in [recovery mode](../lifecycle/recovery-mode.md), carrying the refusal that put it there as its `detail` | `error` | any status |
| a present-but-invalid on-disk manifest, which projects the env degraded — no services, no ports, no `ref` | `warning` | `running` only |
| a manifest asking for an image builder (`imageBuilder: true`) on a deployment that carries no image-builder configuration ([image-builder.md](../../../docs/platform/image-builder.md)) | `warning` | any status |
| a manifest asking for fleet reach (`capabilities.fleetAdmin: true`) on a deployment that was handed no MCP adapter endpoint or bearer reference ([fleet-admin.md](../../../docs/platform/fleet-admin.md)) | `warning` | any status |
| a pod whose `deployment_id` stamp is not this controller's, so it serves a worker from another deployment (D156) — an unstamped pod included | `warning` | `running` only |
| an env that is reached at nothing: it has a Service, the deployment configures no DNS suffix, and the load balancer gave it no IPv4 address ([env-exposure.md](../kubernetes/env-exposure.md)) | `warning` | `running` only |
| a [tool sidecar](../kubernetes/sidecars.md) whose restart counter has moved, naming the tools and why each stopped | `warning` | any status |
| an [advisory setup](../../../worker/docs/setup/advisory.md) blob holding a failed step, naming the commands that failed | `warning` | a worker-status entry |
| the [SSH transport](../../../docs/platform/ssh-transport.md) degraded — one of four, below | `warning` | a worker-status entry, plus a grace for two of them |
| the [web editor](../../../worker/docs/capabilities/editor.md) not answering — below | `warning` | a worker-status entry, plus the same grace |
| the [HTTPS certificate](https-certificates.md) of an env whose worker ends its ports' HTTPS, one of three, below | `warning` | a worker-status entry, plus the same grace for one of them |
| the explaining entry for an env that derives `error` with nothing recorded (below) | `error` | `status == error` |

Two of the three `running`-gated entries are gated because their prose asserts it — an env still
provisioning carries neither. The third, the no-address one, is gated because an env that still
starts may yet be given one. Its remedy is the load balancer's and not the env's, so it names the
cause there is on one that works, a full address range, and it goes the moment the address is there.
An absent manifest is the supported default and stays quiet; only a present-but-invalid one is
named, and only for an env still serving the composition it was built from, because a recovery env
takes the `error` above instead — the mode decides that, without its file being consulted. The
stale-worker entry names Stop → Start as its remedy, because a bare Start no-ops a `running` env and
so cannot swap a live pod.

**The recovery-mode entry takes no status gate at all**, and that is the mode's durability showing
through: a *stopped* recovery env is still in recovery and still owes the operator the reason, so
the entry's prose is written to stay true with no pod under it.

**The setup-failure entry takes no status gate either**, for a different reason: its gate is the
*presence of its input*. `build()` hoists one `setup` local — the worker-status cache entry's blob —
and feeds it both to `Environment.setup` and to this producer, so the two channels cannot disagree: a
cache entry means both, no entry means neither, and a `stopping` env still holding one carries both.
That also fixes the entry's lifetime as the cache entry's, so it needs no prose about a pod. It is a
`warning` rather than an `error` because the advisory sequence continues through failures and gates
no readiness — the env is up and serving with whatever those commands install missing from it, which
is the warning side of the demarcation. It exists because `Environment.setup` reaches only consumers
that render that blob, and the VS Code extension renders `issues` and nothing else.

The entry is keyed on the **failed steps**, not on `overall`, so it can never claim a failure it
cannot name; the two agree by the worker's own reduction (`overall` is `failed` exactly when some
step is). The `detail` names those steps by their `command` — the operator's own
`.kubecoder/config.yaml` text for the apt and `setup:` steps, `cd /work/<checkout> && kc project
setup` for a checkout the worker set up at pod start (its
[advisory setup phase](../../../worker/docs/setup/advisory.md)), so each failing checkout is named —
and sends the fix to the file the failing command lives in, `.kubecoder/config.yaml` or that
checkout's `.kubecoder/project.yaml`, because on a consumer that shows nothing else the entry is the
whole route to the fact.
The output stays where it already is: the bot card's setup section and the pod log. That the prose
varies with the failed set is what keeps it safe under the whole-`Environment` change gate (D166,
[../surfaces/change-reconciler.md](../surfaces/change-reconciler.md)) — it moves only when a step's outcome does, so it
adds no re-render of its own.

**The tool-restart entry takes no status gate either**, because the counter it reads is the live
pod's own: it rides exactly as long as the pod carrying it and is gone when the env is recreated,
which is also its remedy. Which containers are the tool ones comes off the **manifest** — nothing on
the pod marks them, and the composer names a tool sidecar after the tool — so the store intersects the
declared names with the pod's own per-container counters, which is what tells a tool sidecar's restart
apart from the dev container's, a service's or the Samba one's. A declared tool the pod does not carry
contributes nothing, the same divergence rule the service list follows. It is keyed on the **count**
rather than on a termination reason: the count catches every cause, and it stays clear of the
crash-loop verdict, which needs a pod that has never been Ready plus `CRASH_LOOP_RESTART_THRESHOLD`
restarts and so never fires for a single OOMKill on a healthy pod
([status-derivation.md](status-derivation.md)). The termination only supplies the **cause**: the
`detail` names each tool with why it stopped, off the sidecar's most recent termination on the live
pod (`LivePod.sidecar_terminations` — the run that just ended where the container is down, else the
previous one). An `OOMKilled` reason reads *ran out of memory* with the memory limit the pod's spec
declares for that container (`LivePod.container_memory_limits`, left out where none is declared);
any other reason and exit code read verbatim; a pod reporting neither reads *the pod reports no
cause*. It carries **no count, no age and no timestamp**, the termination's own `finishedAt`
included — the change gate compares assembled prose, so a number that moved on every restart would
push a frame to every subscriber. The prose moves only when a different tool restarts or a tool's
cause changes.

It is a `warning` rather than an `error` on the same demarcation the setup failure takes: the pod is
up and every other container is untouched. What is gone is what the advisory sequence installed into
that container, and nothing puts it back — setup runs once per pod, and this producer is report-only.
So its closing sentence is a restart, which runs setup again — except after an out-of-memory kill,
where a restart alone composes the same limit back: the remedy then names
`resources.limits.memory` on the tool's `use:` entry, or on its entry under `tools:` where an inline
tool is among the killed, in `.kubecoder/config.yaml`, and the restart after it.

**The fleet-reach gap entry is the image-builder one's twin**, in every respect that matters here:
same two-half shape, same `warning` severity, same absent status gate, same prose naming the
deployment rather than the env's own file. It is the positive form's complement by construction —
`build()` splits the env's ask out once and feeds both the snapshot's `capabilities.fleetAdmin.enabled`
and this entry from it, so the leaf and the warning can never both be true and never both be false
while the env is asking.

**The image-builder-gap entry takes no status gate either**, and for the plainest reason yet:
neither half it reads is pod state. The manifest is a file in the env's checkout, which a stop leaves
standing, and this deployment's own configuration is not the env's at all — so a stopped env still
asks for a builder this deployment cannot give it, and the entry's prose asserts nothing about a
pod. That prose names the **deployment** as the half that is missing and sends nobody to the env's
`.kubecoder/config.yaml`, which is right as written; the same fault reaches an agent inside the pod
as the `kaniko` client's refusal, which names no cause and points at `kc status`
([image-builder-client.md](../../../worker/docs/image-builder-client.md)). It cannot coincide with
the broken-manifest warning above: reading the key off requires a parsed manifest, and an invalid
one projects as no manifest at all — as does a recovery env's, whose file is not read.

**The SSH-transport entry is one of four, chosen from worker states that cannot coincide**, so at
most one derives. `failed` and `starting` are deliberately **one** entry — the transport is not
accepting connections — because the worker's supervisor alternates them for the whole of a restart
backoff, and an entry keyed on `failed` alone would appear and clear on every pass of that loop
([the sshd capability](../../../worker/docs/capabilities/sshd.md)). `awaiting-identity` gets its
own, because the fix there is the controller's and not the environment's.

`running` carries the other two, and both are keyed on a configured `stepCa` — a bare host key is a
working sshd where none was asked for. They split the certificate's two bad states, and split
exclusively, so the at-most-one property survives:

- **no `certificateNotAfter` at all** — the env is on a bare key, which costs an unknown-host prompt
  and not access, so the entry says connections still work. It names no cause, because an absent
  certificate tells none of the signing path's failures apart
  ([ssh-host-identity.md](ssh-host-identity.md)); it points at the controller's logs, which name it.
- **a `certificateNotAfter` under 24h away, an expiry already past included** — that text stops
  being true, so this state gets its own title and detail rather than a reword. Renewal fires at 48h
  remaining and re-runs every minute ([ssh-host-identity.md](ssh-host-identity.md)), so a healthy env
  never reaches the threshold: an env that does has had the certificate's whole last day of life as
  a renewal window and nothing came out of it.
  The entry is what the operator gets instead of silence: an `@cert-authority` client refuses an
  expired host certificate outright, where a bare key would only have prompted.

None of the four is an `error`: the transport is a second way in, it gates no readiness and no
lifecycle, and the environment runs its workload without it. Like the setup entry above, all four
ride the worker-status entry and take no `running` gate — so none of their prose claims a status.

The two pod-start states carry a **2-minute grace anchored on the pod's `started_at`**, which every
healthy env passes through on the way up. It, the web editor's and the HTTPS certificate's grace
below, and the 24h thresholds of the SSH and the HTTPS certificate are the only conditions on this
channel that read the clock, and each conditions whether an entry derives rather than appearing
*inside* one — the prose still carries no per-read-varying value, so the change gate (D166,
[../surfaces/change-reconciler.md](../surfaces/change-reconciler.md)) stays quiet across repeat reads.
A fault that appears hours later is reported on the first pass that sees it. A worker reporting
`disabled` under an enabled deployment — a pod composed before the switch was turned on — is quiet on
purpose: the next roll composes it, and nothing about it is degraded.

**The web-editor entry follows the SSH transport's "not accepting connections" one** (`_editor_issue`).
The worker runs the editor in every env, so there is no `disabled` and no deployment switch to
consult: any state but `running` is one condition — VS Code's server for the browser is not
answering — and `failed` and `starting` file one entry, which holds steady across the supervisor's
restart loop rather than following it ([the editor capability](../../../worker/docs/capabilities/editor.md)).
It takes the transport's 2-minute grace on the same `started_at` anchor (`_EDITOR_GRACE`), rides the
worker-status entry the same way — so a stopped or unreachable env, and one whose worker predates
the editor, holds none — and goes on the first read after the editor answers. It is a `warning`: the
editor gates no readiness and no lifecycle, and everything else in the env runs without it. Its
prose names no product that frames the editor, and closes on the remedy — the environment's logs,
then a restart.

**The HTTPS entry is one of three, and at most one derives** (`_https_issue`). None does where the
deployment has an HTTPS proxy, where the worker reports `disabled`, or for an env that is reached at
nothing, which has the no-address entry already. In the order they are looked at:

- **the env is reached at an address outside the private ranges**, for which the root may not sign
  ([certificate-authority.md](certificate-authority.md)). It takes no grace, since waiting doesn't help, and
  it names both ways to have HTTPS: a private range for the load balancer, and a DNS suffix.
- **the worker holds no certificate for the host the env is reached at now** — none, one that has ended, or
  one for another host, with which the link doesn't open either. It takes the 2-minute grace on the same
  `started_at` anchor (`_HTTPS_GRACE`). So a changed address can show it until the next tick of the
  certificate loop, a minute at most.
- **the certificate ends within 24h.** Another one is due two days before the end and tried for every
  minute, so a healthy env never gets here.

Such a port gives out nothing of the program while it has no certificate, so the first two also name the way
back to plain HTTP, `sslOffload` off the port and a restart. The last two point at the controller's log, which
names the cause. The root is not compared here: it is on the share, and no read of a card goes there for it.

**A restart with nothing left outstanding does not file here.** An entry on this channel stands until
something clears it, so what earns one is a condition that still costs the operator something — not
merely a thing that happened. An **involuntary restart of the dev container** is the case that does
not: it comes back from its image with the worker in it, and the worker re-runs the advisory setup
sequence at every start, so there is nothing left to ask of anyone. The reason and exit code are pod
**facts** on `PodInfo` (`restartReason` / `restartExitCode`), riding every projection beside
`restartCount`, and a client that holds the env announces the restart off the three of them
([../../../bot/docs/runtime/fleet-view.md](../../../bot/docs/runtime/fleet-view.md)).
The advisory/fact line that licenses a field there rather than an entry here is
[the contracts' conventions](../../../packages/kubecoder-contracts/docs/conventions.md) (D165).

A **tool sidecar's** restart is the other side of that line and does file, above: it comes back from
its image too, but the setup sequence that reached it ran once, from the dev container, and nothing
re-runs it. The environment reports itself healthy with a setup product silently missing — which is
exactly the standing cost an entry exists for.

**Ordering: every error precedes every warning**, so the operator reads the fatal thing first. Within
a severity the order is source order — stored entries in append order, then the live ones in the fixed
order they derive (the SSH-transport, web-editor and HTTPS entries sit after the setup failure and
before dead weight, in that order) — so identical state re-reads identically and the card never
reshuffles.

`cleanup_pending` is the separate field the wire model reserves for actionability, and the controller
derives it from the **same** detection that produces the dead-weight warning, so flag and prose can
never disagree. The prose stays surface-neutral — it names no control, because one producer feeds
every consumer through one generic renderer.

## `status == error` always explains itself

**A `status` of `error` implies at least one `error`-severity entry.** `derive_status` has four paths
to `error` and only one — a recorded error — carries its own explanation, so the projection supplies
the other three: when the status is `error` and the record holds none, it files the explaining entry,
branching on which live shape fired. A wedged-Pending pod gets one naming the blocking reason in the
operator's terms, never the raw Kubernetes token; a crash-looping pod gets one saying its container
keeps crashing and naming the fix-then-Start remedy, in one of two wordings — the predicate answers
*which* loop, and "never becomes ready" is false of a pod that served, so the served pod's entry
opens on the environment having been up instead; a Failed-phase corpse gets the failed-pod entry,
enriched when the corpse carries a terminal reason. Each branch is taken through the same predicate
that drove the status ([status-derivation.md](status-derivation.md)) — one detection, both surfaces —
and `errored` is read *before* every pod check, so a stored error can never double up with a
live-filed one. The crash-loop branch sits ahead of the corpse because the corpse's prose ("the pod
terminated and will not come back on its own") is false of a pod that is up and restarting.

The recovery-mode entry is the channel's other live `error`, and the two are **not** disjoint: a
floor pod can fail like any other pod, and an env whose recovery pod is a Failed-phase corpse carries
both entries because both are true of it. They are independent claims — one about which shape the env
was composed from, one about what its pod is doing now — so neither suppresses the other.

**The invariant is one-directional — do not "complete" it.** An env that is *not* in `error` may still
carry an `error` entry, and that is a feature: `derive_status` reads `delete`/`stop` before `errored`,
so a failure recorded on an env already heading down is carried by an env whose status word is
something else — a teardown that could not finish sits in `deleting` with its entry, and an env the
[upgrade roll](../lifecycle/upgrade-roll.md) stopped and then could not start again reads `stopped`
carrying the roll's own recorded failure. Suppressing the entry on a non-`error` env would mean
*adding* a status-dependent filter that deletes the only record of what went wrong. What a
**commanded** Stop or Kill drops is a separate matter, and it is clear rule 4 below that does it —
not a filter on the read.

## `errored` does not read the projected channel

`derive_status`'s `errored` argument is sourced from **stored** state (`EnvMetadata.has_error`) at
every call site, and stays there. Feeding the projected channel back would be **circular**: the
explaining entries exist *because* `derive_status` returned `error`, so using them as its input closes
a loop. Nothing is lost by keeping the input stored-only: the failed-phase and wedge entries are a
consequence of the status rather than a cause of it, and the recovery-mode `error` is live
*precisely* so it cannot turn the status — the env it describes has a pod, and a stored error would
derive `error` under a healthy one, which is the outcome recovery mode exists to end.

## Clearing the stored list

The store exposes three primitives, all under the env lock like every other mutator
([metadata-record.md](metadata-record.md)): `append_issue` appends one entry of either severity and
never overwrites; `clear_issues` drops every entry; `clear_error_issues` drops only the
`error`-severity ones, so **warnings survive**. The list describes **one attempt**, or the operator's
last command about it, and four rules keep it that way — the last two both run `clear_error_issues`:

1. **Cleared synchronously at the entry point** — `/start` and `/reset` — so the previous attempt's
   entries drop the moment the operator acts rather than when the build works. It runs *after* the
   admission check, so a **refused** admission leaves the recorded failure intact; the upgrade roll
   depends on that.
2. **Cleared again at the top of the attempt's own execution**, bring-up *and* teardown alike. Rule 1
   fires before the attempt is queued and the job slot is taken on the worker thread, so there is an
   unbounded **queued window** in which an out-of-band recorder can append; without this clear such an
   entry outlives the attempt that disproved it and latches a permanent `error` on an env that came up
   healthy. The teardown half is load-bearing rather than symmetric: a teardown that cannot finish is
   re-submitted by delete-resume every tick and an `op=delete` env can reach no other clear, so it is
   the one path that retries its own append. What it trades is visible — a `deleting` env's list is
   empty for as long as its teardown executes.
3. **On success, only the `error` entries are cleared.** A successful attempt proves no error is
   current, so one still standing is a stale out-of-band entry. The severity scoping is a decision,
   not an oversight: a warning recorded by an attempt that goes on to succeed is exactly what the
   operator must still be told, and an unconditional clear would leave a green env with no record of
   what was dropped.
4. **A commanded Stop or Kill drops the `error` entries** — same severity scoping, same reasoning as
   rule 3. An env the operator deliberately shut down reads clean rather than carrying the failure
   that preceded it, an eviction verdict or a build that would not build, as its `status_reason`
   rider and a live `error` entry until the next `/start` or `/reset`. The why-it-died account
   survives in the log. It runs on the metadata the op write just returned, so its `has_error` gate
   reads the record as of that write and a stop with nothing recorded adds no second write. There is
   no `/delete` counterpart: both verbs refuse an `op=delete` env with a `409`, and rule 2's teardown
   half is what bounds that env's list.

A superseded bring-up — one a Stop, Kill or Delete overtook — runs none of these clears, and it does
not record its failure either. The **warnings** it appended since its own rule-2 clear stand until
the next attempt clears, deliberately: a supersede says the operator changed their mind, not that a
warning the attempt recorded was wrong. Its **failure** it drops, whether it aborts at a safe point
or raises between them, because an entry appended behind rule 4's clear would leave the env the
operator just stopped carrying an `error` nothing but a `/start` or `/reset` could drop. The
generation the safe points compare is what tells a superseded attempt from a live one.

**The compare and the append are one unit against the record**, taken under the store's per-env lock
([the gate's leaf rule](../lifecycle/gate.md#lock-ordering-the-gates-short-lock-is-a-leaf) admits the
generation read there). Serialising them is not enough on its own: a recorder descheduled between a
bare compare and its append — for the whole of a supersede *and* its clear — would append behind that
clear. Under the hold the two orderings left are both benign: a recorder that wins the lock after the
supersede reads the bumped generation and writes nothing, and one that wins it first writes an entry
that rule 4's clear, serialised behind the hold, then drops.

There is **no dedup and no cap**: the no-error gates on the out-of-band producers already
deliver one-incident-one-message, and rule 2 bounds growth because every async attempt clears first.
That reasoning is only as good as the clear it rests on — an append on a path with no attempt behind
it would have no bound at all.

## A flat `lastError` reads back as one entry

A record carrying a flat `lastError` object normalizes on read into a one-element `issues` list of
severity `error` carrying its `title`, `detail` and `time`; the legacy `type` has no counterpart on
`EnvIssue` and is dropped. The conversion runs in a `before`-mode validator on the raw record because
the model is `extra="ignore"` — an `after` validator would run with the key already gone, and the env
would read back with `issues == []` and quietly derive a non-error status with its explanation lost.
The record carries no schema marker, so presence of the key is the discriminator, and a `lastError`
that is not an object fails validation rather than degrading — which the read answers by
[repairing the record](metadata-repair.md), the validator's message being what the quarantine log
then prints. Every mutator rewrites the whole record, so the
first write erases the key: a read that tolerates the older shape until it is re-written, not a
standing dual-shape adapter
([change-discipline](../../../docs/conventions/change-discipline.md)).
