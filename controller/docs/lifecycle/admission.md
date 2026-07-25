# The admission gate

Whether a new or resumed environment may run at all. `CapacityService` (`capacity.py`) answers that,
and serves the informational `/capacity` view alongside it. What the controller enforces about the
repo's own `.kubecoder/config.yaml` is [manifest-guards.md](manifest-guards.md); the operations that
consult the gate are [operations.md](operations.md).

## The cap is a per-node environment count (D066)

The cap lives in the controller config as a `nodes` map (`{srvk8s4: {maxEnvironments: N}}`). On
create / start / reset the gate resolves the **target node** — the node whose labels satisfy every
configured env-placement affinity, read off node metadata rather than named in the request — counts
the admission-counting environments already on it, and refuses once that count has reached
`maxEnvironments`.

Admission-counting is a property of the status itself (`EnvStatus.counts_against_admission`:
`provisioning | starting | running`), so the gate never re-derives it. An env with a pod is
attributed by that pod's `nodeName`; one still provisioning has no pod yet and is attributed to the
target node it is heading for. A node carrying no configured cap admits, with a warning logged.

- **start** excludes the env's own slot, so an env that already counts cannot block its own resume.
- **reset** applies the gate, because it ends in a running pod. A `stopped` env does not count, so
  this gates a genuine new slot rather than opening a backdoor around `maxEnvironments`.

**The count is the only capacity governor there is.** Every composed env container books a memory
request of `0` (D124, [pod-composition.md](../kubernetes/pod-composition.md)), so the
kube-scheduler's request-based fit never bounds an env pod and cannot disagree with the cap. That
makes the cap a deliberate overcommit: it admits environments whose *summed limits* exceed what the
node could satisfy if all of them ran flat out, so a node-level OOM tail exists. Limits still cap
each container; the count is what bounds the node. srvk8s4 is a plain fixed-size node whose reported
allocatable is entirely reliable — the count cap is a policy choice, not a workaround for a node that
lies about its memory.

## A refusal is a synchronous 409 (D023)

The gate runs on the API thread, ahead of any metadata write and any scheduled work, so a refusal is
a `409 admission-blocked` on the request itself and never an async `environment.error`. The problem
carries `node` / `runningEnvironments` / `maxEnvironments` extensions, which is what lets the bot
render a capacity refusal naming the numbers rather than a bare conflict. The slug catalog is
[architecture/errors.md](../architecture/errors.md).

Resolving the target node is a live node list, and it has one hard failure: when **no** node matches
the configured placement affinity, `target_node` raises `500 internal` — "no node matches the
configured env placement". That is a placement misconfiguration rather than anything about the
request, and it fails create, start and reset alike, ahead of the cap comparison.

## `/capacity` is an informational memory view

`GET /capacity` reports the controller node's allocatable memory, the running total, the derived
available figure, and every env's `memoryLimit`. It **gates nothing** — the count cap does — and it
deliberately **under-reports**: the running total sums each admission-counting env's `memory_limit`,
which is its *dev container's* limit alone (`profile_memory_limit`), so the service, tool, toolchain
and samba sidecars the env also runs are invisible to it. Read the view as operator visibility, not
as a budget.

Its own two failure modes are both `500 internal`, and both are deployment faults rather than request
faults: the controller's node name is not configured, or that node reports no allocatable memory.
