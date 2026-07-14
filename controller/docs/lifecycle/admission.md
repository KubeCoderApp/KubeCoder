# Admission gate

`CapacityService` (`capacity.py`) decides whether a new or resumed env may run. The gate is a
**per-node environment count cap**, not a memory check (D066): env pods are composed with a **0 memory
request** (D124, [pod-composition.md](../kubernetes/pod-composition.md)), so the scheduler does not
bound them by memory and the count cap is the only capacity governor there is. This supersedes the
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
memory` at 96% requests with only 3 envs, 2026-06-27). Declaring **limits only** is not enough to
avoid that: Kubernetes defaults an omitted request *to the container's limit*, in the API server's
defaulting pass — before admission plugins run, so a namespace `LimitRange` with
`defaultRequest.memory: "0"` never gets to see it. So the **composer** writes `requests.memory: "0"`
onto every composed container that declares a memory limit and no explicit request (D124) — see
[pod-composition.md](../kubernetes/pod-composition.md). With requests at 0, scheduling is bounded only
by the count cap, end-to-end; limits stay to cap usage.

This is a **deliberate overcommit**, taken knowingly. The scheduler no longer protects the node: the
cap admits envs whose *summed limits* exceed what the node could satisfy if every one of them ran flat
out, so a node-level OOM tail exists. Limits still cap each container, and the count cap is what bounds
the node. srvk8s4 is a plain fixed-size 20 GB node — its reported allocatable is entirely reliable; the
count cap is a policy choice, not a workaround for a node that lies about its memory. Measuring real
usage and setting honest per-container requests is deferred work (parked in Triage → Later), not an
oversight.

## /capacity is informational

`GET /capacity` reports the node's allocatable memory, the running total, and the per-env memory
limits — but that figure is **informational only** and gates nothing (the count cap does). It also
**under-reports**: the running total sums each env's `memory_limit`, which is its **dev container's**
limit alone (`config.profile_memory_limit`), so the service/tool/toolchain/samba sidecars the env also
runs are invisible to it. Read the view as operator visibility, not as a budget; honest capacity
accounting rides with the deferred honest-requests work above.
