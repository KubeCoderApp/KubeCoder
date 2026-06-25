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
- **`create_pod`** — handles two distinct 409 shapes: an *object-being-deleted* 409 (the full-sync
  restart racing the old pod's termination) is retried by polling until the same-named pod is gone,
  capped at a deadline; a plain *AlreadyExists* 409 (an operator Retry whose pod is already up) is a
  success no-op that leaves the existing pod in place. Any other 409 re-raises.
- deletes are **404-tolerant** (already gone is success).

The terminating-pod wait and the already-exists no-op are what make bring-up idempotent for
[recovery](../lifecycle/recovery.md) Retry and the [sync](../lifecycle/sync.md) restart.
