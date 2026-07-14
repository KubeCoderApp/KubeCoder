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

- a recorded `last_error` detail always wins;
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
the rider arrives through the **first** bullet — the recorded-`last_error` branch that already wins —
with no new rule here. Derivation stays a pure function of `(op, pod, errored)`; what changed is that
something now writes `errored`.

**The gap, stated:** a pod that reaches a failed phase **without ever having been observed alive
under the current op** carries no pod-alive marker, so the recorder declines it and nothing explains
it. Such an env still derives `error` off the phase and still emits exactly one loud
`environment.error` — no worse than before — but its card carries no `status_reason`. See [the price
of the marker](../lifecycle/recovery.md).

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
