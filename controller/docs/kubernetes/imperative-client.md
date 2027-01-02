# The imperative Kubernetes client

`K8sClient` (`k8s.py`) is the only code in the controller that touches the `kubernetes` client:
create/get/list/watch/delete over the pods, Services, Secrets and ConfigMaps of one namespace,
cluster-scoped node reads for admission, and two reads against the aggregated `metrics.k8s.io` API —
the named node's `NodeMetrics` (cluster-scoped) and the namespace's `PodMetrics` — which serve the
capacity view's memory usage. What those objects contain is
[pod-composition.md](pod-composition.md); the streaming view of the same cluster is
[watch.md](../state/watch.md).

## Every per-env object is created here, not by the chart (D022)

The chart deploys static infrastructure only — KubeCoder's own Deployments with their Services, the
controller's RBAC and the ConfigMaps they read (D022). Everything an environment consists of is composed per request from that env's manifest
plus controller config and applied through this client, so no second reconciler sits between an
operator action and the cluster: a `/stop` deletes the pod and nothing else, and the next `/start`
re-applies the same ConfigMap, Secret and Service over the survivors.

The controller's Role grants exactly that shape (D051): `create/get/list/watch/delete` on pods (never
`update` — a pod is replaced, not patched), the same plus `update` on services/secrets/configmaps
because a start re-applies them, and cluster-scoped `get`/`list` on nodes for the
[admission gate](../lifecycle/admission.md). The metrics reads are granted alongside them:
`get`/`list` on `metrics.k8s.io` `nodes` in the same cluster-scoped role (NodeMetrics is
cluster-scoped) and on `metrics.k8s.io` `pods` in the namespaced one. It holds **no** `pods/exec`, and
no RBAC-authoring verb either — no `serviceaccounts`/`roles`/`rolebindings`, no `escalate`/`bind`: an
env pod needs no Kubernetes identity of its own, because nothing in it calls the API server.

Construction is split so tests inject a fake: `connect` loads the in-cluster (or local) config and
builds the real `CoreV1Api`/`CustomObjectsApi` over one `ApiClient`, the constructor just holds them.
(`metrics.k8s.io` has no generated client in the `kubernetes` package, so its two reads
go through the generic custom-objects surface, naming the group, version and plural themselves.)
`connect` **verifies the API server's certificate**, and only a deliberate opt-out weakens that:
`KUBECODER_K8S_VERIFY_SSL` turns verification off on an explicit false-y value (`0`, `false`, `no`,
`off`) and on nothing else — unset, blank or unrecognised all verify. Nothing here loads a CA bundle
of its own; `load_incluster_config` has already wired the ServiceAccount's. The opt-out exists for a
cluster whose API-server CA certificate the image's X.509 verification rejects — microk8s' carries no
`keyUsage` extension, and the controller's Python refuses such a certificate — and it leaves the
connection pod-network-local and ServiceAccount-token authenticated, with one WARNING naming what
was disabled.

## The per-call deadline is `IMPERATIVE_REQUEST_TIMEOUT_SECONDS = 30.0`

One `_timeout()` seam spreads `_request_timeout` into **every** imperative read and write, so no path
is ever issued untimed. The sync client's blocking calls run off the event loop in `anyio` worker
threads, and a wedged TCP connection to the API server holds its thread-pool slot forever: without a
deadline a full API-server outage burns every slot with no fail-fast.

The value sits between two other timers. These are request/response calls (normally sub-second), not
the watch's long poll, so 30 s is comfortably below `WATCH_TIMEOUT_SECONDS` (300) — a call still
outstanding at 30 s is wedged, not slow — and it frees the slot roughly twenty times faster than
`STALENESS_DEADLINE_SECONDS` (600) would have the crash-only watchdog bounce the pod, while still
absorbing a loaded but live API server.

## The `metrics.k8s.io` reads are the only tolerant ones

Every other read here raises: a failure is an outage its caller has to see. The two aggregated-metrics
reads invert that — a 403, a 404, a 503, a read timeout, a connection error and a payload the
controller cannot parse all yield **absent** (`None`), never an exception.

What makes them different is what sits below them. `metrics.k8s.io` is not the API server but an
aggregated APIService served by metrics-server: its RBAC grant ships in the chart and is deployed
separately from this code, so a 403 is the ordinary state until that grant lands; the APIService may
not be registered at all; and on a cluster whose datastore is k8s-dqlite, as microk8s' is,
`v1beta1.metrics.k8s.io` flapping is a known symptom of that datastore's watch-cache freeze rather
than a metrics-server fault of its own. Those are states of a dependency, not incidents in the
controller — and they are read for an interactive operator request that has to answer whether or not
usage figures exist.

The same reasoning caps the effort spent on them. Each read is issued **once**, inside the same
`_timeout()` deadline as every other call: no retry-with-sleep, because a flapping APIService may not
add seconds of latency to a request whose successor re-reads anyway.

`None` is *no reading*, never zero — a node reporting 0 bytes and a metrics API that did not answer
are different results and stay distinct at this seam. The pod tier carries that distinction twice
over: an unavailable read is `None` as a whole, while a pod the metrics API holds no sample for is
simply missing from an otherwise-available mapping. A pod's usage in it is the sum over its
containers, because a `PodMetrics` object carries no pod-level total.

A failed read leaves **one** WARNING line naming the HTTP status — the part that separates "the grant
is not deployed" (403) from "the APIService is flapping" (503) — and no traceback: an unavailable
metrics API is the expected state, so it is a degradation notice an operator can grep for, not an
incident report restacked on every request.

## Idempotent applies

Every write is re-drivable, so an operator Retry or a restart never lands an env in `error` on a
benign conflict:

- **`_create_or_replace`** (ConfigMap/Secret) — create, and on a 409 replace in place.
- **`create_service`** — create when absent, else read-modify-write the read object: `spec.ports`
  replaced with the freshly composed set, and the composed exposure annotations **merged** into what
  the object already carries. The allocated `clusterIP` and the LoadBalancer ingress survive, so an
  env keeps its LB IP for its lifetime. No delete-and-recreate, so a `/start` or a restart applies
  `ports:`/`expose:` deltas without dropping the IP — and re-stamps the annotations with them. One
  shared helper does that merge for both Service kinds, and why it merges rather than replaces is
  [env-exposure.md](env-exposure.md). Offload front Services reconcile as a set of their own —
  [https-offload.md](https-offload.md).
- **deletes are 404-tolerant** — already gone is success.

### `create_pod`: a live pod is kept, a dead one is replaced

A same-named pod is not automatically a *healthy* pod. A node-pressure eviction leaves the pod object
behind (failed phase, `status.reason=Evicted`), and env pods are `restartPolicy: Always`, so nothing
revives it: an evicted env pod is terminally dead and still holds the name. Treating every
AlreadyExists 409 as "fine, it exists" would make the operator's Retry a guaranteed no-op on exactly
the envs that most need it, leaving Kill-then-Start as the only recovery. So the plain-AlreadyExists
branch takes **one** read of the existing pod and classifies it through the single
`live.pod_liveness_from_obj` predicate — the same seam the departure detector uses, never a state
inferred from the 409 body. An object with no status yet classifies as *not dead*, the safe
direction. Four outcomes, the whole vocabulary of the method:

| Outcome | What happens |
| --- | --- |
| `created` | first-time create, or a `/start` whose old pod is already gone |
| `already-exists-live` | success **no-op**: the existing pod is left in place |
| `already-exists-terminating` | the *object-being-deleted* 409: **wait** for the name to free, then create |
| `already-exists-dead` | the corpse is **deleted, then** the new pod is created |

The wait (after the delete, and on a read that found the pod terminating) polls until the name frees,
capped at `POD_DELETE_WAIT_SECONDS` (60 s).

### When the name does not free up: two failures, two sentences

At the cap the name is still taken, so **the create never happens** and `create_pod` raises
`PodNameStillTaken`. Its `str()` is the account of the incident, and it is the **log's**:
`_bring_up`'s catch-all arm logs it and records prose of its own on the card, so this text is what
whoever diagnoses the failure reads ([issues-channel.md](../state/issues-channel.md)) — and the two
cases never share a sentence, because *"did the controller delete that pod?"* is the question it
exists to answer:

| Failure outcome | The message says |
| --- | --- |
| `already-exists-dead-not-gone` | the pod was dead, **the controller deleted it**, it was still present 60 s later, and the replacement was never created |
| `already-exists-terminating-not-gone` | the pod still holds the name, **the controller deleted nothing** (it read `terminating`/`absent`), it was still present 60 s later, and the new pod was never created |

The original 409 is **chained** (`raise … from exc`) as diagnostic context and never used as the
message: it says the pod "already exists", which on the replace path the controller had itself just
made false. The *object-being-deleted* 409 — a pod the controller never touched, still Terminating at
the cap — re-raises unchanged instead; that 409's own text is honest.

**Why the corpse delete is safe.** The interval `[corpse deleted → new pod created]` is the one window
in which an env carries the pod-alive marker with no pod — what the departure detector's absent branch
fires on ([departure.md](../lifecycle/departure.md), [pod-alive-marker.md](../state/pod-alive-marker.md)).
`create_pod` is only ever called from inside `_bring_up`'s `gate.job` slot, so the detector's
epoch/in-flight gate suppresses it for the window's whole length; and the `…-not-gone` raise, which
exits the window with no pod behind it, is covered because `_bring_up`'s `except Exception` →
`_record_error` sits **inside** that same `with` block, latching the error while the slot is still
held and tripping the detector's no-recorded-error gate. No instant leaves an env marked, pod-less,
error-free **and** slot-free — any future exit from this window has to keep that true.

## One log line per mutating operation

Because this is the only seam that mutates the cluster, nothing can mutate it unlogged — which is what
lets the log answer the deleted-that-pod question after an incident. Every mutating operation leaves
**exactly one** INFO line naming the object **kind**, its **name** and the **outcome**
(`_log_mutation`), from the vocabulary above plus `replaced`, `deleted`, `force-deleted (zero grace)`
and `not-found (already gone)`. Each says what actually happened: a 404-tolerant delete never claims
a `deleted`, a Kill never reads like a Stop, a pod that raced away is never reported as one the
controller waited for, and the two `…-not-gone` failures are ERROR and are two lines for the reason
their error text is two sentences. A Secret's line carries its name, never its data; the mechanical
style is [code-style.md](../code-style.md).

A **read** logs only when its result changes the branch taken, and then at its own call site — never
inside the shared `get_pod`/liveness seams, which cannot see why the read was taken. Five qualify:
`create_pod`'s classify above (all four outcomes, the `failed` one at WARNING); `wait_for_pod_gone`
when it actually had to poll (how long, or the cap hit — both lines neutral about who deleted the
pod, since only the caller knows); `wait_for_service_address` on the same terms, its cap at WARNING
([provisioning.md](../lifecycle/provisioning.md#compose-and-apply)); and the two confirming reads
that live elsewhere, the pod-alive stamp's ([pod-alive-marker.md](../state/pod-alive-marker.md)) and
the departure detector's ([departure.md](../lifecycle/departure.md)). Everything else stays quiet:
the watch is the record of what *exists*, this seam records what the controller *did*.

The tolerant metrics reads are the one exception, and they invert the rule: they log on **failure**
rather than on a branch, because a failure is the whole of what they report to their caller. What
that line carries is above.
