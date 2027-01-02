# The admission gate

Whether a new or resumed environment may run at all. `CapacityService` (`capacity.py`) answers that,
and serves the `/capacity` view alongside it. What the controller enforces about the
repo's own `.kubecoder/config.yaml` is [manifest-guards.md](manifest-guards.md); the operations that
consult the gate are [operations.md](operations.md).

## The cap is a per-node environment count (D066)

The cap lives in the controller config as a `nodes` map (`{node-1: {maxEnvironments: N}}`), beside an
optional `defaultMaxEnvironments` for every node without an entry there
([below](#a-node-nobody-named-takes-the-default-cap-d319)). On this page `maxEnvironments` is a node's
cap, whichever of the two it comes from. On create / start / reset the gate resolves the **target
node** ([below](#the-target-node)), counts the environments occupying a slot there, and refuses once
that count has reached `maxEnvironments`.

- **start** excludes the env's own slot, so an env that already counts cannot block its own resume.
- **reset** applies the gate, because it ends in a running pod. A `stopped` env holds no slot —
  neither term below is true of it, its pod being gone is what `stopped` derives from — so this
  gates a genuine new slot rather than opening a backdoor around `maxEnvironments`.
- **A capacity-exempt env** holds no slot at all and is admitted to start, restart and reset on any
  count (D290, below). Its create is counted like any other.
- **A scheduled timer run's start** is held to a higher cap, `maxEnvironments` plus
  `timers.overflowSlots` (D283, below). Every other start, create and reset is held to
  `maxEnvironments`.

**The count is the only capacity governor there is**, the overflow allowance a term of the same
count. Every composed env container books a memory
request of `0` (D124, [pod-composition.md](../kubernetes/pod-composition.md)), so the
kube-scheduler's request-based fit never bounds an env pod and cannot disagree with the cap. That
makes the cap a deliberate overcommit: it admits environments whose *summed limits* exceed what the
node could satisfy if all of them ran flat out, so a node-level OOM tail exists. Limits still cap
each container; the count is what bounds the node. The cap is a policy choice, not a workaround for
a node that misreports its allocatable memory.

## The timer overflow allowance (D283)

`check_admission(env=…, overflow=…)` takes `overflow=True` for a scheduled timer run's
start only — `EnvironmentService.start(env_id, overflow_timer=<timer id>)`, which the prompt runner
passes for a run naming its scheduled timer
([runs.md](../timers/runs.md#a-scheduled-run-may-start-above-the-cap-on-a-lease-d283)). The cap that
start is compared against is the node's `maxEnvironments` plus `timers.overflowSlots`, one global
value added to every node's own cap (default 0, which admits nothing above it). The gate answers
whether the admission is an **overflow start** — the count already at or above the node's own cap —
and only such a start composes a pod carrying the `kubecoder.local/overflow-lease` annotation. Below
the cap a scheduled run takes an ordinary slot, and its pod carries no lease: the slots are overflow
above the cap, not a budget of their own, so a timer run below the cap still uses up a slot the
operator's next start would have had.

Which environments occupy a slot is unchanged: the allowance is on the cap comparison, never in the
slot count itself. A leased env is counted like any other, and the lease only says how many of the
counted envs sit above the cap: an env occupying a slot whose live pod carries the lease is one
`overflowEnvironments` counts (`_slot_counts_on`, below). The overflow is judged per node, against
that node's own cap. A capacity-exempt env's start is never an overflow start, so its pod carries no
lease, and a lease an exempt env's pod does carry is not in `overflowEnvironments` (D290).

## A slot is held by a counting status *or* a pod (D209)

`_on_the_node` is the one predicate for which envs are on a node, and the gate's per-node count, the
`/capacity` view's own count and its committed-memory header total all go through it; the slot
count then leaves the capacity-exempt envs out (D290, below). An env is on the node — and, unless it
is exempt, occupies a slot — when its **status** counts
(`EnvStatus.counts_against_admission`: `provisioning | starting | running`) **or** it holds a **pod
object** — either term, not both. The pod term takes any pod whatever its phase: Running, Pending,
Terminating and a Failed corpse alike, since `Environment.pod` is non-null exactly when the watch
cache holds a pod for the env, and no phase of it is free of the node.

The union is D140's fail-closed posture applied to the accounting itself. A pod is what holds memory
on the taint-dedicated node, and its lifecycle is independent of the derived status, so an
`error` / `stopping` / `deleting` env whose pod is still scheduled keeps its slot until that pod is
gone. Keying the count off the status alone would release the slot the moment the status moved while
the pod went on occupying the node — admitting a new env against capacity that is physically taken.
The status term is what keeps a **pod-less** `provisioning` env counted against the node it is
heading for, so two concurrent creates still serialise. The union never counts fewer envs than
either term would alone.

An env with a pod is attributed by that pod's `nodeName`; one without is attributed to the target
node it is heading for.

`_slot_counts_on` walks the store's envs once per node and returns all three figures the gate and
`/capacity` report (`_NodeCounts`): the slot count, how many of those sit on a timer overflow slot,
and the capacity-exempt envs on the node beside them.

The stricter count bites the automated callers too, and that is accepted rather than bypassed: the
boot [upgrade roll](upgrade-roll-failures.md#at-the-cap-a-refusal-takes-the-rest-of-the-pass-with-it)
and the stuck-env pass's automatic bring-back ([stuck-env.md](stuck-env.md)) both re-check admission per
env, so envs neither of them touches can refuse the starts they issue. Each records the refusal on
the env it refused rather than working around it.

## A capacity-exempt env holds no slot (D290)

An env whose `.kubecoder/config.yaml` sets `capabilities.capacityExempt: true` stands outside its
node's count. Some environments use almost no memory and must always be startable, even at a full
node; the exemption is how such a project says so. `_slot_counts_on` leaves an exempt env out of
the slot count whatever its status or pod, and `check_admission(env=…)` returns before the count
comparison when the admitted `env` is exempt. So its start, restart and reset are never refused at
the cap — nor are the boot upgrade roll's and the stuck-env pass's restarts of it, which reach the
gate through `start()`. The exemption skips the **count** only: the no-cap check runs first, so on a
node with no cap at all an exempt env is refused like any other (D140, below) — a configuration
fault, not a full node.

**The repository's own word, read off its checkout.** The flag the gate reads is
`Environment.capabilities.capacityExempt.enabled`, which the store projects from the env's
**current** on-disk manifest (`ManifestCapabilities.capacity_exempt`), the way it reads the
`fleetAdmin` ask — so an edit to the key applies to the gate from the next read, with no restart.
No list of exempt projects lives in the controller config. The file must be there for the env to be
exempt: a manifest-less env — recovery mode, or a `config.yaml` absent or invalid — reads `false`
and is counted.

**Create is not exempt.** `create()` gates with no `env` — before the environment exists and before
the bring-up clones the checkout that would carry the key — so a create is counted like any other,
and an exempt project's first environment is refused at a full node.

**No count of its own.** Exempt envs are not bounded at all: they are meant to be small and always
on, and sizing `maxEnvironments` for everything else is the operator's job. They are reported
beside the count instead — `exemptEnvironments` on the at-cap refusal and on `/capacity` counts the
exempt envs on the node by the same status-or-pod rule and attribution as the slot count, none of
them in `runningEnvironments`. The admitted env the gate excludes from that walk is never exempt,
since an exempt one returned before it.

**It never wants a slot.** The early return answers "not an overflow start", so a scheduled timer
run that starts an exempt env takes no overflow slot and its pod carries no lease (D283, above); and
the prompt runner's first-in, first-out wait (D284) never makes such a run give way, nor lets it
hold a waiting run back
([runs.md](../timers/runs.md#a-scheduled-run-waits-for-a-slot-first-in-first-out-d284)).

**Its memory still counts.** An exempt env's live pod is memory the node really carries, so it is in
`/capacity`'s `committedMemory` (below): the exemption is applied on top of `_on_the_node` for the
slot count alone.

## The target node

Under a placement with labels, the target is the node whose labels satisfy every pair of
`placement.nodeAffinity`, read off live node metadata rather than named in the request. Under a
placement without labels it is the controller's own node, `settings.node_name`, and no node is
listed: the one the composer then binds the pod to
([node-placement.md](../../../docs/platform/node-placement.md#without-labels-the-controllers-own-node-d318)).

Each way has one hard failure, and both are `500 internal`: **no** node matches the labels ("no node
matches the configured env placement"), or the controller was not told its node ("controller node
name is not configured"). Either is a fault of the deployment rather than anything about the request,
and it fails create, start, restart and reset alike, ahead of the cap comparison.

## A node nobody named takes the default cap (D319)

The `nodes` map is keyed by a **hand-typed node name**, which a chart for anyone's cluster cannot
know. `defaultMaxEnvironments` is for that: `_cap_on` reads the node's own entry first, one of `0`
included, and the default for a node without one. It is unset by default, so a deployment that names
its nodes goes on refusing one it did not name.

## The gate fails closed on an uncapped node (D140)

The name in the map and the target node, which is resolved at run time, can disagree. A node-key
typo, a node rename, or a second node picking up the placement labels all produce a lookup miss. With
no `defaultMaxEnvironments` to fall back on, that miss is **refused**, with the same
`409 admission-blocked` the at-cap path raises: the title names the uncapped node, and the detail
names the two keys that would cap it, `controllerConfig.nodes.<node>.maxEnvironments` and
`controllerConfig.defaultMaxEnvironments`, and says to redeploy. The refusal carries the `node`
extension **alone** — there is no cap to report — so a consumer that wants to name the numbers has
nothing to read and falls back to the title and detail, which is why the detail is written to carry
the whole meaning.

Failing closed follows from the count being the only governor: admitting on a miss would disable it
silently while still reading as protection. It surfaces the misconfiguration
at the first create — the operator adds a cap — rather than admitting unbounded environments,
which carry no memory request to stop them either. This is the fail-loud posture the config already
takes for a missing `resources.limits.memory` (`assert_memory_limits` refuses startup); the gate
does it at the decision point rather than at startup, so it needs no cluster query to validate the
map against the live nodes.

## A refusal is a synchronous 409 (D023)

The gate runs on the API thread, ahead of any metadata write and any scheduled work, so a refusal is
a `409 admission-blocked` on the request itself and never an env left asynchronously in `error`. An
**at-cap** refusal carries `node` / `runningEnvironments` / `maxEnvironments` /
`overflowEnvironments` / `overflowSlots` / `exemptEnvironments` extensions — `maxEnvironments` the
node's own cap, whatever cap the refused start was held to — which is what lets the bot's card and
`kc`'s refusal line render a capacity refusal naming the numbers, the overflow in use and the exempt
envs beside the count, rather than a bare conflict. The
slug catalog is [architecture/errors.md](../architecture/errors.md).

## `/capacity` reports measured memory beside the gate's own pair (D190)

`GET /capacity` answers "how full is the node". Its **memory** figures gate nothing — the count cap
does — and the view carries that count and the node's cap beside them, so the screen and a refusal
name the same numbers. Four kinds of figure:

- **The admission figures are the gate's own.** `runningEnvironments`, `overflowEnvironments` and
  `exemptEnvironments` are `_slot_counts_on` over the view's node — the same call the gate refuses
  on, never `len(environments)`, which counts pod-less rows too — and `maxEnvironments` is that
  node's cap off the same `_cap_on`, **null** when it has neither an entry nor a default. Null is the
  state the gate refuses closed on (D140), never an unlimited node; the count still answers.
  `overflowSlots` is `timers.overflowSlots`. The wire names are the ones the at-cap refusal's
  extensions carry, so nothing was coined for the view.
- **Usage is measured**, from the aggregated `metrics.k8s.io` API. The header `usedMemory` is the
  **whole node's** usage (`NodeMetrics`) — everything on the node, system pods and the controller
  included — so it is *expected* to exceed the sum of the env rows. Each env row's `usedMemory` is
  its own pod's usage (`PodMetrics`); an env with no pod reports `null`.
- **Committed is the commitment Kubernetes actually holds**: the sum of **every** container's
  memory limit in the env's live pod spec — the dev container plus the native init/sidecar
  containers. A container with no limit, or one whose limit does not parse, contributes nothing.
  Because the count cap deliberately overcommits, `committedMemory` may exceed `allocatableMemory`
  — nothing clamps, floors or warns.
- **`allocatableMemory`** still comes off the node object, unchanged.

**The figures are counted on the controller's own node**, `settings.node_name`, off the Downward API.
Under a placement without labels that is the gate's node too. Under labels the gate resolves *its*
node from live node metadata, and the two are the same by configuration rather than by a shared
lookup: the controller's storage anchor and the env-placement labels both name the node holding the
share ([node-placement.md](../../../docs/platform/node-placement.md)). So the view states the figures
the gate would compute, and `CapacityView.node` needs no second resolution of its own.

Committed is read per env row and totalled separately, and the **header total** applies the same
`_on_the_node` predicate the gate's count does, without the exemption: a capacity-exempt env holds
no slot, but its pod holds memory, so it is summed. A **row** reports its pod's spec whenever a pod
exists, whatever the status, and holding that pod puts the env on the node, so an env winding down
contributes its committed memory for as long as its pod stands. An env with **no** pod has no spec
to read: its row falls back to the profile's memory limit as a prospective size, and it never
reaches the total — committed reports what the cluster holds, not what a start would ask for. That
fallback is the dev container's limit alone
([reconcile-from-cluster.md](../state/reconcile-from-cluster.md)), so a row's committed figure grows
when the env starts and its sidecars are counted too.

The two metrics tiers are the route's only **tolerant** reads
([imperative-client.md](../kubernetes/imperative-client.md)), and that tolerance is what the view is
built around: the route still answers `200` with the allocatable and committed figures, usage
degrades to `null`, and each tier degrades independently of the other. `null` is "no reading", never
a measured zero. The core-apiserver reads — the node read and the live-pod-spec list — keep their
failing posture: if those fail there is no view left to degrade to, and the request fails.

Its own two hard failures are both `500 internal`, and both are deployment faults rather than request
faults: the controller's node name is not configured, or that node reports no allocatable memory.
