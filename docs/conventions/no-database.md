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
- the host part of the env's `<env-id>.<suffix>` DNS name (`exposure.dnsSuffix`),
- the **join key** the controller correlates its sources on.

Every object the controller creates for an environment carries two labels (`constants.py`):
`app.kubernetes.io/managed-by=kubecoder`, which selects everything this controller owns, and
**`homelab.local/env-id`**, which ties an object to its environment. One selector on the second
recovers all of an env's objects in a single query, which is what removes the need for a separate
store of truth. The one object the controller owns outside every environment, its image digest
cache (the ConfigMap `kubecoder-image-digests`,
[pod-composition.md](../../controller/docs/kubernetes/pod-composition.md#facility-images-are-composed-by-digest-and-no-pull-policy-is-forced-d274)), carries the
first alone.

## Who reads from what

- The **controller** reassembles an `Environment` on every read rather than caching one: the
  `metadata.json` record for identity, the desired-op marker and the runtime facts that must outlive
  the pod, the checked-out `.kubecoder/config.yaml` for the env's shape, the Kubernetes watch's live
  pod and Service snapshots, and the worker's `GET /status` for in-pod detail. The gathering seam and what each
  source is allowed to decide are
  [reconcile-from-cluster.md](../../controller/docs/state/reconcile-from-cluster.md).
- The **bot** never touches the cluster, and what it holds of an environment is a **cache, not a
  record**: an in-memory fleet seeded by `GET /environments` on every connect to the controller's
  state stream and advanced by the frames that stream pushes
  ([fleet-view.md](../../bot/docs/runtime/fleet-view.md)). It is never read back as truth by anything
  but the bot's own rendering, nothing of it is durable, and the next connect re-reads it whole. The
  operator's `Envs` / `/ls` fetches for itself.
- The **mcp-server** adapter has the same shape over surface ① alone (D151).

The property to preserve: **no component is the sole memory of an environment.** Anything that must
survive a restart is a Kubernetes object, the `metadata.json` record, or derivable from one of them.
