# The imperative Kubernetes client

`K8sClient` (`k8s.py`) is the only place that touches the `kubernetes` client. The controller
orchestrates **imperatively** — create/get/list/watch/delete on pods/services/secrets/configmaps and
the per-env ServiceAccount in its own namespace, plus cluster-scoped node reads for
[admission](../lifecycle/admission.md) (D051). It **never execs** (the in-pod exec path is the env's
own scoped RBAC — see [exec-rbac.md](exec-rbac.md)). The chart deploys only static infrastructure; the
controller creates every per-env object itself (D022). Construction is split (`connect` loads
in-cluster/local config and builds the real `CoreV1Api`/`RbacV1Api`; the constructor just holds them)
so tests inject a fake.

## Every call is timed

A single `_timeout()` seam spreads a per-call request deadline (`_request_timeout`) into **every**
imperative read and write — there is no untimed path. Without it a wedged TCP connection to the
apiserver would block its `anyio` thread-pool slot forever, so a full apiserver outage would burn
every slot with no fail-fast. The deadline is short (sub-second calls), comfortably less than the
watch's long-poll timeout, and frees a wedged slot far faster than the watchdog would bounce the pod.

## Idempotent applies

The writes are built to be re-driven safely (so an operator Retry or a sync restart never lands the
env in `error` on a benign conflict):

- **`_create_or_replace`** (ConfigMap/Secret/SA/Role/RoleBinding) — create, and on a 409 replace in
  place.
- **`create_service`** — reconcile in place: create when absent, else read-modify-write only
  `spec.ports`, **preserving the allocated `clusterIP` and the LoadBalancer ingress** (the LB IP + DNS
  are held for the env's lifetime). No delete-and-recreate, so a `/start` or full-sync applies
  port/expose deltas without dropping the IP.
- **`create_pod`** — handles two distinct 409 shapes, and the *AlreadyExists* one splits by whether
  the pod that holds the name is alive or dead (below). Any other 409 re-raises.
- deletes are **404-tolerant** (already gone is success).

The terminating-pod wait and the already-exists handling are what make bring-up idempotent for
[recovery](../lifecycle/recovery.md) Retry and the [sync](../lifecycle/sync.md) restart.

### `create_pod`: a live pod is kept, a dead one is replaced

A same-named pod is not automatically a *healthy* pod. A node-pressure eviction leaves the pod
object behind (a failed phase, `status.reason=Evicted`), env pods are `restartPolicy: Always` and
nothing recreates them — so an evicted env pod is **terminally dead**, and it still holds the pod
name. Treating every AlreadyExists 409 as "fine, it exists" therefore made the operator's Retry a
guaranteed no-op on exactly the envs that most needed it: only a Kill (which force-deletes the
corpse) followed by a Start recovered them.

So the branch takes **one** read of the existing pod and classifies it through the single
`live.pod_liveness_from_obj` predicate — the same seam the [pod-alive
marker](../lifecycle/recovery.md) and the departure detector use; the pod's state is never guessed
from the 409 body, and there is no second phase check anywhere. Four outcomes, the whole vocabulary
of the function:

| Outcome | What happens |
| --- | --- |
| `created` | the happy path — first-time create, or a `/start` whose old pod is already gone |
| `already-exists-live` | a success **no-op**: the existing pod is left in place (an operator Retry re-driving a bring-up whose pod is already up) |
| `already-exists-terminating` | the *object-being-deleted* 409: **wait** for the pod to go, then create |
| `already-exists-dead` | the corpse is **deleted, then** the new pod is created (two API operations) |

An object with no status yet classifies as *not dead* — the safe direction: a pod the controller
cannot judge is left alone.

### When the name does not free up: two failures, two sentences

The wait after the delete (and after a read that found the pod `terminating`) is capped at
`POD_DELETE_WAIT_SECONDS` (60 s). At the cap the name is still taken, so **the create never
happens** and `create_pod` raises `PodNameStillTaken`. Its `str()` is what the operator reads:
`_bring_up` records it verbatim as the error `detail`, which becomes the env's `status_reason` and
the body of the bot's error card. So it names **what the controller did**, and the two cases do not
share a sentence:

| Failure outcome | The message says |
| --- | --- |
| `already-exists-dead-not-gone` | the pod was dead, **the controller deleted it**, it was still present 60 s later, and the replacement pod was never created |
| `already-exists-terminating-not-gone` | the pod still holds the name, **the controller did not delete it** (it read `terminating`/`absent`), it was still present 60 s later, and the new pod was never created |

The original AlreadyExists 409 is **chained** (`raise … from exc`) as diagnostic context, never used
as the message: it says the pod *"already exists"*, which on the replace path the controller had
just made false itself — and *"did the controller delete it?"* is precisely the question this
seam's error text and [logs](../lifecycle/recovery.md) exist to answer. (The separate
*object-being-deleted* 409 — a pod the controller never touched, still Terminating at the cap —
does re-raise unchanged: that 409's own text is honest, and its re-raise is slice 006 LV-01 / #67.)

**Why this delete is safe.** It is the only controller-initiated pod delete **not** preceded by an
op change of its own, so it needs its own argument (slice 082's pod-delete rule; see
[recovery](../lifecycle/recovery.md)). It is *not* "a dead pod cannot be carrying the pod-alive
marker" — the marker lives on the env record, not on the pod, and the very corpse being deleted may
have stamped it while it was alive. The reason is the **window**: the only dangerous interval is
`[corpse deleted → new pod created]`, during which the env has the marker but no pod — precisely
what the departure detector's absent branch fires on. That interval lies entirely inside
`create_pod`, which is only ever called from inside `_bring_up`'s `gate.job` slot, so the job slot
is provably held for its whole length and the detector's epoch/in-flight gate suppresses it.

The `…-not-gone` raise above **is** an exit from that window — the corpse is gone and no pod
replaces it — and it is safe for the second half of the same argument, which is load-bearing and
therefore written down: `_bring_up`'s `except Exception` → `_record_error` sits **inside** the same
`with self._gate.job(...)` block, so the failure is latched **while the slot is still held**, and
the recorded error then trips the detector's own no-recorded-error gate (`departure._suspect`).
There is no instant at which the env sits marked, pod-less, error-free **and** slot-free. Any future
exit between the delete and the create must keep that true.

## Every mutating operation logs one line

When a pod vanishes on prd, the log has to answer one question: **did the controller delete it?**
This module is the *only* place that touches the `kubernetes` client, so it is the one seam where
that can be guaranteed — nothing can mutate the cluster unlogged. Every mutating operation therefore
leaves **exactly one** INFO line naming the **kind** (pod, service — main *and* the HTTPS-offload
front services — ConfigMap, Secret, ServiceAccount, Role, RoleBinding), the **object name**, and the
**outcome** (`_log_mutation`). Stdlib `logging`, `%`-style lazy args, no structured-logging
framework ([code-style](../code-style.md)); a Secret's line carries its *name*, never its data.

One settled vocabulary, shared with `create_pod`'s outcomes above:

| Outcome | Level | What it means |
| --- | --- | --- |
| `created` | INFO | the object was created |
| `replaced` | INFO | it existed (a 409, or a `create_service` reconcile) and was replaced in place |
| `already-exists-live → no-op` | INFO | the existing pod is alive and was left alone (D7) |
| `already-exists-terminating → waited, then created` | INFO | the name was on its way out; the wait cleared it |
| `already-exists-absent → the name was already free; created` | INFO | the 409'd pod raced away before the read: nothing deleted, nothing waited for |
| `already-exists-dead → deleted + created` | INFO | the corpse was deleted and the new pod created |
| `already-exists-dead-not-gone` | **ERROR** | *the controller deleted a pod and put nothing back* |
| `already-exists-terminating-not-gone` | **ERROR** | the controller deleted nothing; the name never freed |
| `deleted` | INFO | the graceful delete removed the object |
| `force-deleted (zero grace)` | INFO | the Kill escape hatch destroyed the pod where it stood (slice 051) |
| `not-found (already gone)` | INFO | the 404-tolerant delete found nothing (never "deleted") |

Each line says what *actually happened*: a 404-tolerant delete never claims a `deleted`, a pod that
raced away is never reported as one the controller "waited" for, and a Kill never reads like a Stop.

The two failures are the incident this seam exists to make diagnosable, so they are the loudest lines
in the module and they are **two**, not one — the same split, for the same reason, as the two
sentences in the section above (`_log_name_still_taken` mirrors `_name_still_taken`). Never collapse
them: the log and the error card the operator is reading beside it may not disagree about who deleted
the pod. Neither ever logs `created` — on those paths the create did not happen.

The *terminating* failure is reached on **two** paths, and they differ in what the controller
actually saw: the plain-AlreadyExists branch **classified** the existing pod (one `get_pod`, and the
line reports what it found), while the *object-being-deleted* branch takes **no read at all** — only
the 409's own body said the object is going away. So a line may attribute a read only to the former;
the latter names the 409 instead. The *"the controller deleted nothing"* half is identical on both,
because it is the half that answers the operator's question — and that half is the one that may
never drift from the error card.

Counting the lines on a corpse replace: it is **two mutating operations** (a delete and a create),
but the path also runs the classify read and a wait that really does poll, so the trace an operator
sees is *classified dead → deleted → waited → created*. "One line per mutating operation" is a rule
about mutations, not a budget for the path.

### The reads that log — and the ones that do not

The rule is: **log a read whose result changes the branch taken.** Four qualify, and each logs its
outcome at its **call site** — never inside the shared seams (`get_pod`, `pod_alive.pod_snapshot_now`,
`pod_alive.pod_now`, `live.pod_liveness_from_obj`), which cannot see *why* the read was taken and
would fire identically for every caller:

1. **The pod-alive stamp's confirming read** (`pod_alive.py`) — it decides whether the durable
   `podAliveAt` marker is written, and that marker is the precondition for every branch in
   [recovery](../lifecycle/recovery.md)'s departure detection. It logs what the read found (alive /
   terminating / failed / absent) and whether it stamped — including the declines the read itself
   cannot see, which the in-lock re-check makes and which are **two different events**, so they are
   two different lines:
   - **the record moved under the read** — a `set_op` landed (a `/stop` → `/start` racing the read),
     so the op *instance* changed and the evidence is about the old pod. The stamp declines and the
     **marker stays clear**: this is the line an operator staring at a marker-less running env is
     looking for.
   - **a concurrent observer stamped it first** — same op instance, marker already set. `observe()`
     has two production callers and both are live at controller start (the watch hook fires as the
     cache warms; the recovery pass backfills every already-running env), so two observations of one
     unstamped, alive env clear the record gate together as a matter of routine. The loser's evidence
     is redundant — it is the same evidence — and it declines. Nothing moved, the **marker is set**,
     and the line says exactly that rather than reporting an unset marker or a race that did not
     happen.
2. **The departure detector's confirming read** (`departure.py`) — it decides whether a durable,
   *loud* error is latched on an env: the single most valuable line in an eviction incident. Two
   incidents, **two lines** (the corpse that stayed behind vs the pod that went away), mirroring the
   two curated error texts; the `alive` outcome logs too ("I checked, the pod is fine"). The corpse's
   line carries the raw `restart_reason` token **verbatim** — the error card is deliberately curated
   and never dumps a Kubernetes token, and the log is the surface where dumping it is exactly right.
   But **dumping the token and captioning it as the cause of death are different things**, and the
   corpse's line makes the *same three-way split* as `failed_pod_error` for the same reason (the
   operator reads them side by side, so they may not contradict each other):
   - `Evicted` — pod-level, lifted unconditionally, and the one held token that really is about this
     death. It names the cause.
   - a token held **about a different event** — the extraction only ever lifts a container reason
     from `last_state.terminated`, i.e. a restart the pod *survived* (`OOMKilled`, `Error`). It is
     logged verbatim, *as the last restart reason*, together with the fact that it names no cause for
     the death. Presenting it as the reason for the death would send the operator chasing a memory
     limit for a pod a node reboot killed.
   - **nothing held** — the common node-reboot corpse, whose tokens the extraction drops entirely.
     The line says the controller holds no reason; it neither alleges the cluster was silent (this
     module never read the fields that would say) nor guesses an eviction (which always carries
     `Evicted`).
3. **`create_pod`'s read of an existing same-named pod** — the read that decides whether a pod is
   **destroyed**; all four outcomes log, and the `failed` one is a WARNING (a pod is about to be
   deleted). Its result is also what selects between the two failure outcomes above.
4. **`wait_for_pod_gone`, when it actually had to poll** — how long the pod took to go, plus its
   outcome (gone, or the cap hit). An instant-gone wait is silent. Both of its lines stay **neutral
   about who deleted the pod**: it cannot know (teardown calls it too), and only the caller holds
   that flag — which is why the failure outcome is named at the call site.

Everything else is silent: `_get`'s happy path, the `list_*` reads, `ping`. The watch is the
system's record of what *exists*; this seam's job is to record what the controller *did*.
