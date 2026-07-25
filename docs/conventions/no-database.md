# No database — state lives in Kubernetes

KubeCoder has **no database**. An environment's state is the Kubernetes objects that make it up plus
a per-env `metadata.json` file on the ZFS share (D019/D046); every component rebuilds its view by
reading those. Nothing about an env is held in a second place that could drift out of agreement.

## env-id is the key

An env-id is `<slug>-<6 hex>`: the slug is the GitHub `owner/Name` lowercased and reduced to a
DNS label (`naming.slugify`, capped at 50 characters so the suffix fits under Kubernetes' 63-char
label limit); the hex is `secrets.token_hex(3)`, so several environments can target the same repo
(D027). Being DNS-label-safe by construction is what lets one identifier be all of:

- the **primary key** of the REST API (`/environments/{envId}`),
- the **object name** of the env's pod and its Service, and the stem of every other per-env object —
  `<env-id>-control` (the control-token Secret), `<env-id>-env` (the config ConfigMap),
  `kc-env-<env-id>` (the exec RBAC trio),
- the host part of the env's `<env-id>.home` DNS name,
- the **join key** the controller correlates its sources on.

Every controller-created object carries exactly two labels (`constants.py`):
`app.kubernetes.io/managed-by=kubecoder`, which selects everything this controller owns, and
**`homelab.local/env-id`**, which ties an object to its environment. One selector on the second
recovers all of an env's objects in a single query, which is what removes the need for a separate
store of truth.

## Who reads from what

- The **controller** reassembles an `Environment` on every read rather than caching one: the
  `metadata.json` record for identity and the desired-op marker, the checked-out
  `.kubecoder/config.yaml` for the env's shape, the Kubernetes watch's live pod and Service
  snapshots, and the worker's `GET /status` for in-pod detail. The gathering seam and what each
  source is allowed to decide are
  [reconcile-from-cluster.md](../../controller/docs/state/reconcile-from-cluster.md).
- The **bot** never touches the cluster. It is a stateless adapter over the controller: it lists
  environments **on demand** when the operator asks, and otherwise renders the `Environment` snapshot
  each surface-② event carries. Its startup `GET /environments` is a reachability log line, not a
  restore — the response is discarded and nothing is rebuilt
  ([http-service.md](../../bot/docs/runtime/http-service.md)).
- The **mcp-server** adapter has the same shape over surface ① alone (D151).

The property to preserve: **no component is the sole memory of an environment.** Anything that must
survive a restart is a Kubernetes object, the `metadata.json` record, or derivable from one of them.
