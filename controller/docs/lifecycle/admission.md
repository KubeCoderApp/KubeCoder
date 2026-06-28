# Admission gate

`CapacityService` (`capacity.py`) decides whether a new or resumed env may run. The gate is a
**per-node environment count cap**, not a memory check (D066) — the node is ballooned, so its reported
allocatable memory is unreliable as a budget, and a count cap matches that reality. This supersedes the
earlier memory-sum gate (D013/D023).

## The count cap

The cap lives in the controller config as a `nodes` map (`{srvk8s4: {maxEnvironments: N}}`). On
`create`/`start`/`reset` the gate resolves the **target node** — the node whose labels satisfy the
configured env-placement affinity (the zpool + performance labels, read off node metadata) — counts
the admission-counting envs already on it (`provisioning|starting|running`, via
`EnvStatus.counts_against_admission`), and raises `409 admission_blocked` when that count is already at
`maxEnvironments`. The problem carries `node`/`runningEnvironments`/`maxEnvironments` extensions, which
the bot renders as an operator-friendly capacity refusal. A `start` excludes the env's own slot so it
doesn't double-count; a `reset` applies the gate because it ends in a running pod (a stopped env does
not count, so this gates the genuine new slot, not a backdoor). A node with no configured cap admits
with a warning.

## The scheduler must agree: requests are zeroed

The count cap only bounds admission; the **kube-scheduler** independently fits pods by summed
resource **requests**. If composed pods carried memory requests, the scheduler would fill the node on
requests first and reject envs well under the count cap (srvk8s4 hit `FailedScheduling: Insufficient
memory` at 96% requests with only 3 envs, 2026-06-27). So KubeCoder pods declare memory **limits**
only, and a namespace `LimitRange` (`defaultRequest.memory: "0"`) forces every omitted request to 0
rather than to the limit (D124) — see [pod-composition.md](../kubernetes/pod-composition.md). With
requests at 0, scheduling is bounded only by the count cap, end-to-end; limits stay to cap usage.

## /capacity is informational

`GET /capacity` still reports the node's allocatable memory, the running total, and the per-env memory
limits — but that figure is **informational only** (ballooning makes it untrustworthy) and does not
gate anything. It exists for operator visibility, not for admission.
