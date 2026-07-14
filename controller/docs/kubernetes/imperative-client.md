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
