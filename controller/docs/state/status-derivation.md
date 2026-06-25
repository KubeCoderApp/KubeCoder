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

The **provisioning vs starting** split mirrors the two creation paths in the lifecycle state machine —
a first build (`op=create`) reads `provisioning`, a resume (`op=start`) reads `starting`. A recorded
bring-up failure wins over the absent pod, because such a failure never created a pod to read a phase
from. Sticky-running across an involuntary pod restart is intentionally not modelled (it would need
stored history); a briefly not-ready pod reads as provisioning/starting.

## The status_reason rider (D092)

When the env detail is projected (`store.py`), a curated `status_reason` is attached for the operator:

- a recorded `last_error` detail always wins;
- otherwise, **only** for a still-coming-up env (the derived pending statuses — not `pod.ready`, so a
  Failed-phase pod gets no misleading rider), the live pod's raw `waiting` reason + image is curated
  into a friendly phrase (`Downloading <image>`, `Image pull failed: <image>`, else `Starting pod`).
  The raw Kubernetes token is never surfaced.

## Setup suppression (D092)

The env's `setup` blob (the worker's advisory-setup progress) is **suppressed** while the env is
`stopping`/`starting`/`stopped`, so a restarting env never shows a stale "Setup succeeded" line from a
prior run; a running env keeps its setup line. The setup-status change is also what drives a re-render
event — see [events.md](../surfaces/events.md) and [notifications.md](../surfaces/notifications.md).
