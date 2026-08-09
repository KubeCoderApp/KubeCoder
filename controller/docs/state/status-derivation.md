# Status derivation

An env's `status` is a **pure function** of the recorded desired op (`metadata.json`) and the live
pod (D012/D046) — `derive_status(op, pod, errored)` in `status.py`. Because it is pure, a controller
restart or a missed/duplicate watch event re-derives the same value; there is no stored status to
drift. What the env *says about itself* is a separate channel with its own rules
([issues-channel.md](issues-channel.md)); the sources gathered around this function are
[reconcile-from-cluster.md](reconcile-from-cluster.md).

## The truth table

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
and the one `pod_liveness` predicate every other consumer resolves through
([pod-alive-marker.md](pod-alive-marker.md)) — one source of truth, so the table and that predicate
cannot drift. The **provisioning vs starting** split mirrors the two creation paths in the lifecycle
state machine: a first build (`op=create`) reads `provisioning`, a resume (`op=start`) reads
`starting`. A recorded bring-up failure wins over the absent pod, because such a failure never created
a pod to read a phase from. Sticky-running across an involuntary pod restart is deliberately not
modelled — it would need stored history — so a briefly not-ready pod reads as provisioning/starting.

## A wedged-Pending pod derives `error`

A `Pending` pod blocked on a reason that cannot self-resolve without an operator fix and a pod
recreate genuinely *can't start*, which is the demarcation for `error`. The classifier is
`wedged_reason` (`live.py`, beside `FAILED_PHASES` for the same no-drift reason): a `Pending` pod
whose container `waiting_reason` is in the fixed `TERMINAL_WAITING_REASONS` set
(`CreateContainerConfigError`, `CreateContainerError`, `InvalidImageName`), or that carries the
pod-level `Unschedulable` condition, is wedged; every other pod is not.
[manifest-guards.md](../lifecycle/manifest-guards.md) links here for the secrets-omission case, which
reaches the cluster as `CreateContainerConfigError`.

- **Reason-based, never time-based.** The predicate is a pure, instantaneous function of the extracted
  pod snapshot — no clock, no grace period, no stored verdict — so derivation stays re-derivable
  (D046) and the verdict self-clears the moment the pod is unblocked or replaced.
- **`ImagePullBackOff` is excluded**, by operator ruling: a stuck pull can self-heal and is already
  visible as `starting` plus the `Image pull failed: …` rider below. The still-coming-up reasons
  (`ContainerCreating`, `PodInitializing`, `Pulling`) are out too, so a healthy bring-up never flips.
- **One detection drives both surfaces.** The same predicate answer that turns the status `error` is
  what the projection branches on to file the explaining entry
  ([issues-channel.md](issues-channel.md)), so status and explanation cannot disagree. The rider stays
  null for a wedge — it is gated on the pending statuses — making this case issue-only.
- **Recovery never fires on it.** The stuck-env pass requires the env to have *no* pod, so the two
  mechanisms are complementary. `pod_liveness` still reads a Pending pod as `alive` — it answers "is
  the pod present and not failed", not "can it become ready" — so the pod-alive marker and the
  departure detector are untouched.

## `LivePod.deleting` is consumed, but not here (D154)

A **terminating** pod (a deletion timestamp is set) is *still a present pod* to this table: `op=stop`
→ `stopping`, and under a bring-up op it derives the pending value from its `ready` flag. The flag's
consumer is the [uncommanded-departure detector](../lifecycle/departure.md), which reads it through
`pod_liveness` as the **earliest signal** that an env's pod is leaving, while the pod is still there
to prove it existed. The detector records an error, and *that* recorded error is what this table turns
into `error`, on the row already here — so a departing env goes `running → error` in one step rather
than flickering through `starting`, and this function learns no new rule.

## The `status_reason` rider (D092)

When the env detail is projected (`store.py`), a curated `status_reason` is attached for the operator:

- the **newest recorded `error`**'s detail always wins (`EnvMetadata.latest_error`) — and a
  **title-only** entry therefore rides no reason at all, which is the designed outcome for a producer
  with nothing curated to add rather than a hole to backfill from the title
  ([issues-channel.md](issues-channel.md)). A stored **warning** does not take this branch either: it
  is not a failure, so it neither becomes the env's `status_reason` nor robs a healthily-provisioning
  env of the phrase below;
- otherwise, **only** for a still-coming-up env (the derived pending statuses — not `pod.ready`, so an
  env derived `error` gets no misleading rider), the live pod's raw `waiting` reason and image are
  curated into `Downloading <image>`, `Image pull failed: <image>`, or else `Starting pod`. The raw
  Kubernetes token is never surfaced, and a pull reason with no image falls back to the generic
  phrase rather than emit `Downloading None`.

The curated phrase advances **live** during a long image pull, because `status_reason` sits in the
tracked detail tuple, so a change to it alone fires a re-render — the watch drives it as the pod's
waiting condition changes (see [events.md](../surfaces/events.md)).

### A Failed-phase pod is explained through the recorded-error branch (D154)

A `Failed` pod — the node-pressure eviction that leaves the pod object behind — derives `error` off
the phase and gets no *pending* rider, the second bullet being gated on the pending statuses. Its
explanation arrives through the **first** bullet instead: the [failed-pod
recorder](../lifecycle/departure.md) records an honest error for it, so the rider is that error's
detail with no new rule here. Derivation stays a pure function of `(op, pod, errored)`; something else
writes `errored`. That recorder declines a pod which reached a failed phase **without ever having been
observed alive under the current op** ([pod-alive-marker.md](pod-alive-marker.md)), so such an env
carries no `status_reason` — the rider has nothing stored to read. It is still explained: the
projection files its own failed-phase entry onto the [issues channel](issues-channel.md), so the card
says what happened even when the rider is silent.

## Worker-derived detail is presence-based, not suppressed (D092/D099)

The worker's live detail — advisory-setup progress (`setup`), session state and tunnel state — comes
from the in-memory `WorkerStatusCache`, which holds the last `WorkerStatus` pulled from a running
env's `GET /status` (see [notifications.md](../surfaces/notifications.md)). The projection attaches
that detail purely from **cache-entry presence**: a running, reachable env has an entry and projects
its detail; a stopped or unreachable env has no entry and projects none.

**There is no suppression step, and there must not be one.** A restarting or stopped env structurally
cannot show a stale "Setup succeeded" line because the data is not there — `WorkerStatusCache.pop`
evicts the entry on every exit from running-and-reachable. Absence is a property of the source, not a
status-keyed filter over it; adding such a filter would put two places in charge of what the operator
sees, which is how one of them ends up wrong. A setup-status change also drives a re-render event —
[events.md](../surfaces/events.md), [notifications.md](../surfaces/notifications.md).
