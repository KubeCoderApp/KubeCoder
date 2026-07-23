# Status derivation

An env's `status` is a **pure function** of the recorded desired op (`metadata.json`) and the live pod
(D012/D046). Because it is pure, a controller restart or a missed/duplicate watch event always
re-derives the same value — there is no stored status to drift.

## The truth table

`derive_status(op, pod, errored)` (`status.py`):

| op | pod | → status |
| --- | --- | --- |
| delete | any | deleting |
| stop | present | stopping |
| stop | gone | stopped |
| create/start | recorded error | error |
| create/start | gone | provisioning / starting |
| create/start | present, Failed phase | error |
| create/start | present, Ready | running |
| create/start | present, wedged Pending | error |
| create/start | present, not-ready | provisioning / starting |

The failed-phase set the table reads (`FAILED_PHASES`) lives in `live.py`, next to the pod extraction
and the one `pod_liveness` alive/terminating/failed predicate every other consumer resolves through
(the pod-alive marker, see [storage-and-metadata.md](storage-and-metadata.md)) — one source of truth,
so the table and that predicate cannot drift.

The **provisioning vs starting** split mirrors the two creation paths in the lifecycle state machine —
a first build (`op=create`) reads `provisioning`, a resume (`op=start`) reads `starting`. A recorded
bring-up failure wins over the absent pod, because such a failure never created a pod to read a phase
from. Sticky-running across an involuntary pod restart is intentionally not modelled (it would need
stored history); a briefly not-ready pod reads as provisioning/starting.

## A wedged-Pending pod derives `error` (slice 110)

A `Pending` pod blocked on a reason that does not self-resolve without an operator fix and a pod
recreate genuinely *can't start* — the D165 demarcation for `error` — so the table no longer reads
it as `provisioning`/`starting` forever. The classifier is the terminal-waiting predicate
`wedged_reason` (`live.py`, next to `FAILED_PHASES` for the same no-drift reason): a `Pending` pod
whose container `waiting_reason` is in the fixed `TERMINAL_WAITING_REASONS` set
(`CreateContainerConfigError`, `CreateContainerError`, `InvalidImageName`), or that carries the
pod-level `Unschedulable` condition, is wedged; every other pod is not.

- **Reason-based, never time-based.** The predicate is a pure, instantaneous function of the
  extracted pod snapshot — no clock, no grace period, no stored verdict — so derivation stays
  re-derivable (D046) and the verdict self-clears the moment the pod is unblocked or replaced.
- **`ImagePullBackOff` is excluded** (operator ruling, slice 110). A stuck pull can self-heal and
  is already visible: it keeps status `starting` and the "Image pull failed: …" `status_reason`
  rider. The still-coming-up reasons (`ContainerCreating`, `PodInitializing`, `Pulling`) are not
  in the set either, so a healthy bring-up never flips to `error`.
- **One detection drives both surfaces.** The same predicate answer that turns the status `error`
  is what the fourth producer (below) branches on to file the explaining `error` entry — curated
  prose naming the blocking reason, never the raw k8s token. Derivation itself still never reads
  the projected channel (the anti-circularity rule below).
- **`status_reason` stays null for the wedge** — issue-only, mirroring the Failed-phase precedent:
  the rider's live-pod phrase is gated on the derived pending statuses, and a wedged env derives
  `error`.
- **Recovery never fires on it.** The stuck-env recovery pass requires the env to have *no* pod
  (`_is_stuck`, `recovery.py`); a wedged pod is present, so the two mechanisms are complementary
  and never both fire on one env. `pod_liveness` still reads a Pending pod as `alive` — it answers
  "is the pod present and not failed", not "can it become ready" — so the pod-alive marker and the
  departure detector are untouched.

## `LivePod.deleting` is consumed — but not here (D154)

A **terminating** pod (`deleting=True` — a deletion timestamp is set) is *still a present pod* to this
table, and reads exactly as it always has: `op=stop` → `stopping`, and under a bring-up op it derives
the pending value from its `ready` flag. **The truth table is unchanged.**

What changed is that the flag is now *read* by someone: the [uncommanded-departure
detector](../lifecycle/recovery.md) consumes it (through the one `pod_liveness` predicate in `live.py`)
as the **earliest signal** that an env's pod is leaving — the moment it starts terminating, while the pod
is still there to prove it existed. The detector records an error, and *that* recorded error is what
this table then turns into `error` — on the row that was already here (a recorded error wins over the
pod). So a departing env goes `running → error` in one step rather than flickering through `starting`,
without this function learning a single new rule.

## The status_reason rider (D092)

When the env detail is projected (`store.py`), a curated `status_reason` is attached for the operator:

- the **newest recorded `error`**'s detail always wins — `EnvMetadata.latest_error`, the most
  recently appended `error`-severity entry of the [stored issue
  list](storage-and-metadata.md#the-startup-issues-list-issues-slice-103-d165). A stored **warning**
  does not take this branch: it is not a failure, so it neither becomes the env's `status_reason` nor
  robs a healthily-provisioning env of the phrase below;
- otherwise, **only** for a still-coming-up env (the derived pending statuses — not `pod.ready`, so a
  Failed-phase pod gets no misleading rider), the live pod's raw `waiting` reason + image is curated
  into a friendly phrase (`Downloading <image>`, `Image pull failed: <image>`, else `Starting pod`).
  The raw Kubernetes token is never surfaced. The curated phrase now advances **live** during a long
  image pull, because the reconcile re-render gate also fires on a `status_reason`-only change (the
  k8s watch drives it as the pod's waiting condition changes) — see
  [events.md](../surfaces/events.md).

### A Failed-phase pod is no longer riderless (D154)

The second bullet still holds — a failed pod never gets a *pending* rider, and the truth table above
is unchanged — but the env is no longer left **without an explanation**. A `Failed` pod (the
node-pressure eviction that leaves the pod object behind) was always *loud* and always *mute*: the
table derived `error` from the phase, which emitted `environment.error`, while nothing recorded
**why**. The [failed-pod recorder](../lifecycle/recovery.md) now records an honest error for it, so
the rider arrives through the **first** bullet — the recorded-error branch that already wins — with
no new rule here. Derivation stays a pure function of `(op, pod, errored)`; what changed is that
something now writes `errored`.

**The gap, stated — and where it now stops:** a pod that reaches a failed phase **without ever having
been observed alive under the current op** carries no pod-alive marker, so the recorder declines it
and nothing is *recorded* about it. Such an env still derives `error` off the phase and still carries
no `status_reason`, because the rider has nothing stored to read — see [the price of the
marker](../lifecycle/recovery.md). What changed in slice 103 is that it is no longer **unexplained**:
the projection files its own failed-phase entry onto the issues channel below, so the card says what
happened even when the rider is silent.

## The issues channel (D165)

`Environment.issues` is the env's one error/warning channel, and — like `status` itself — it is
**assembled per read** by the store projection (`_assemble_issues`, `store.py`), never stored whole.
It is **always present**, `[]` when the env has nothing to say. Each entry is pure prose (a severity,
a title, an optional detail, an optional time) with no `kind` and no id, so a consumer renders
entries generically and can never branch on issue identity.

Three families feed one list, each classified by the single demarcation `IssueSeverity` encodes —
**`error` = the env can't start**, everything else = **`warning`**:

| Family | Source | Severity | `time` |
|---|---|---|---|
| the [stored issue list](storage-and-metadata.md#the-startup-issues-list-issues-slice-103-d165) | `EnvMetadata.issues` — what the last attempt has to say about itself | **as recorded** (either) | **as recorded** |
| live dead-weight detection | `DeadWeightDetector.detect`, already gathered for the projection | `warning` | null |
| the live pod restart reason | `LivePod.restart_reason` — the controller's own view; the retired `PodInfo.restart` advisory carried it before | `warning` | null |
| a broken on-disk manifest, **running envs only** | `_load_manifest`'s invalid-vs-absent signal — a present-but-malformed `.kubecoder/config.yaml` | `warning` | null |
| a stale worker, **running envs only** | `LivePod.deployment_id ≠ Settings.deployment_id` — the pod was composed by a previous deployment (D156) | `warning` | null |

The live families are **re-derived on every read and deliberately not tied to startup**: a copy
the operator has just cleaned up stops being reported on the next read, not at the next bring-up.
Their `time` is null because a detection timestamp of "now" on a value recomputed every read is
noise, not information.

**The broken-manifest warning (slice 110).** A malformed on-disk manifest is projected degraded —
no services, no ports, `ref=None` — exactly as an *absent* one is, because `_load_manifest` returns
a `None` manifest for both. The two are told apart by a second, invalid-vs-absent signal it carries
out: an **absent** manifest is the supported D060 default and stays quiet; a **present-but-invalid**
one files this warning, which is the only thing that names the degradation. It is gated on the
derived `running` status — `_load_manifest` is pod-state-agnostic and `work/` survives a stop
(D099), so a stopped env can carry the invalid signal too, but "it is running with no services or
ports" would be false there. Being a live producer, it self-clears: the manifest is re-read every
projection (D045), so the next read after the file is fixed drops the warning with no stored state
to unwind.

**The stale-worker warning (slice 110).** A running env whose live pod carries a `deployment_id`
other than the controller's own (`Settings.deployment_id`) is serving a worker composed by a
*previous* deployment ([D156](../lifecycle/upgrade-roll.md)). The [upgrade roll](../lifecycle/upgrade-roll.md)
recreates every running env's pod under the current deployment, but an env whose bring-up was in
flight when the roll ran is skipped and left on the old worker — surfaced today only at the roll's
log-only give-up site (`upgrade_roll._skip_in_flight`). This producer derives the same skew **live**
off the pod stamp, so it catches *any* stale pod, not only the give-up case, and it is a `warning`
rather than an `error`: the pod is running and serving, so the "can't start" demarcation does not
apply. A **missing** stamp (a `None`, pre-stamp pod) counts as stale for the same reason the roll
treats it so — it is not this controller's id. Being a live producer it self-clears: the moment the
pod is recreated under the current id (a Stop → Start, or the next roll) the next read drops the
warning with no stored state to unwind. Its prose names the Stop → Start remedy, because a bare Start
no-ops a `running` env (`environment_service.start`) and so cannot swap a live pod.

**Ordering: every error precedes every warning**, so the operator reads the fatal thing first. Within
a severity the order is source order (stored entries in append order, then the live families in a
fixed order), so identical state re-reads identically and the card never reshuffles.

**`cleanup_pending`** rides alongside, carrying the actionability the entries deliberately do not: it
is true exactly when dead weight was detected — the *same* detection that feeds the warning, so the
flag and the prose cannot disagree. The entry itself has no action and no payload; its prose is what
points the operator at the cleanup function. That prose is deliberately **surface-neutral** — it says
the copies go away by an operation, and names no control: one producer feeds every consumer through
one generic renderer, and the bot renders the same entry on both the env-detail card and the
proactive notification, only the latter of which carries a Clean up button.

### The invariant: `status == error` always explains itself

**`status == error` implies at least one `error`-severity entry.** `derive_status` has three paths
to `error` and only one of them records anything, so the projection supplies the other two: when
the status is `error` and the record holds no error, the fourth producer files the explaining
entry, branching on which live shape fired — the **failed-phase entry** for a corpse, or the
**wedge entry** naming the blocking reason for a wedged-Pending pod. The branch is taken through
the same `wedged_reason` predicate that drove the status (one detection, both surfaces). `errored`
is read *before* both pod checks (the truth table above), so a stored error can never double up
with a live-filed entry.

These entries are a **fourth producer** and its rules are the live families', not the stored
list's:

| Property | Value |
|---|---|
| Family | **live re-derived** — like the two warnings, unlike the stored list |
| Severity | **`error`** — the only live producer that files one |
| `time` | **null** — re-derived every read |
| Cleared by | **the condition no longer deriving** — the pod replaced (corpse) or unblocked/replaced (wedge), exactly as the restart warning clears. Not by an attempt, not by `/reset` |

It needs no storage: the condition is recomputed from the pod on every read, so when the pod is
replaced (or the wedge unblocks) the entry simply stops being derived.

**The invariant is one-directional — do not "complete" it.** The converse is deliberately *not*
required: an env that is **not** in `error` may still carry an `error` entry, and that is a feature.
`derive_status` reads `delete`/`stop` before `errored`, so an env holding a recorded error that is
then killed derives `stopped` **while keeping its error entry** — which is precisely what [the manual
promises about Kill](../../../manual/docs/behavior/lifecycle.md) (the environment keeps the error text
it last recorded, and you may still see it on the card while it sits there stopped). Suppressing the
entry on a non-`error` env would mean *adding* a status-dependent filter: more code, to delete a
documented behaviour. The stored entry survives by construction — stop and kill only record an op and
never touch the stored list.

The one env that legitimately shows an empty channel while carrying a failure is a **`deleting`** one
whose teardown is *executing*: a teardown clears the list as its first act (clear rule 2, [stored
list](storage-and-metadata.md#the-startup-issues-list-issues-slice-103-d165)), so the emptiness is
confined to that window and no durable end state changes.

### Why `errored` does not read the projected channel

`derive_status`'s `errored` argument is sourced from **stored** state (`EnvMetadata.has_error`) at
every call site, and stays there. Feeding the projected channel back into it would be **circular**:
the fourth producer's entries exist *because* `derive_status` returned `error`, so using them as
that function's input closes a loop. The two live *warning* families can never contribute an
`error`, and the failed-phase and wedge entries are a consequence of the status rather than a
cause of it, so nothing is lost by keeping the input stored-only.

## Worker-derived detail is presence-based (D092/D099)

The worker's live detail — advisory-setup progress (`setup`), session state, and tunnel state —
comes from the controller's in-memory worker-status cache, which holds the last `WorkerStatus` pulled
from a running env's `GET /status` (see [notifications.md](../surfaces/notifications.md)); the
controller no longer reads a worker status file off the share. The projection attaches that detail
purely from **cache-entry presence**: a running, reachable env has an entry and projects its detail;
a stopped or unreachable env has **no** entry and projects none. There is no suppression step — a
restarting/stopped env structurally cannot show a stale "Setup succeeded" line, because the data
simply isn't there (the entry is evicted when the env leaves running-and-reachable). The setup-status
change is also what drives a re-render event — see [events.md](../surfaces/events.md) and
[notifications.md](../surfaces/notifications.md).
