# Reconcile from the cluster — no database

The controller has **no database** (D019/D046). An `Environment` is reassembled on every read from the
durable and live sources, so nothing about an env is stored in a second place that could drift. The
system-wide framing is [no-database](../../../docs/conventions/no-database.md); this doc is the
controller's gathering seam — the sources, the join key, and what the projection is allowed to decide.

## The four sources

`EnvironmentStore` (`store.py`) gathers, per env:

1. **`metadata.json`** on the share → identity (`envId`/`repo`), `createdAt`, the display name, the
   managing client, and the desired-op marker (`create|start|stop|delete`), the only
   controller-managed lifecycle state
   ([metadata-record.md](metadata-record.md)). It carries one worker-derived value, the env's
   recorded last activity, which the controller folds in from each `/status` pull
   ([notifications.md](../surfaces/notifications.md#the-environments-last-activity)). The env's
   session set outlives a pod too, but is read from the worker's own registry beside this file
   rather than copied into it ([status-derivation.md](status-derivation.md)).
2. the on-disk **`.kubecoder/config.yaml`** manifest in the primary checkout → the env's *shape*
   (profile, services, ports, capabilities, ref, the declared `repos`). Read **fresh every time**
   (D045), so an ad-hoc edit takes effect on the next read. The one env whose file is *not* read is
   one in [recovery mode](../lifecycle/recovery-mode.md), whose pod is the constant floor: its
   declarations were never applied, so projecting them would describe a pod that does not exist, and
   the file is no evidence either way — a manifest refused by a validator or by `compose` parses
   perfectly here.
3. the live **pod and Service** snapshots from the watch cache (`live.py`) → phase, ready, node and
   the load balancer's addresses, plus the container names the pod's spec declares
   ([watch.md](watch.md)). An address is what the env is reached at where it has no DNS name. The name
   is **not** among them — it is derived from the env-id and the deployment's suffix, never read
   back off a live object ([env-exposure.md](../kubernetes/env-exposure.md)).
4. the worker's **`GET /status`** (surface ③), held in the in-memory `WorkerStatusCache` keyed by
   env-id → tunnel state, advisory setup, whether the env is in use, and the env's whole Claude Code
   session set — which alone of these does not ride the projection. The controller **pulls** it — the cache is fed on the SSE
   path ([notifications.md](../surfaces/notifications.md)) and read
   synchronously here, exactly like the pod cache — and the worker never dials out (D002). This detail
   is projected from cache-entry **presence** ([status-derivation.md](status-derivation.md)).

`EnvironmentBuilder.build` is a pure function of those inputs. The store is the impure half: it
gathers them, and detects the env's dead-weight repo copies ([shared-repos.md](shared-repos.md)) before
handing everything to the builder. It also decides `lastEnvActivity` before the call, off the one
worker-status entry the projection reads: the instant of this projection while that entry says the
env is in use, the record's value otherwise (D287,
[env-activity.md](../../../docs/architecture/env-activity.md)). `project` hands that in-use bit back
beside the `Environment` for the [change reconciler](../surfaces/change-reconciler.md#an-in-use-envs-instant-is-not-a-change),
and `get` is its `Environment` alone. `status` itself is a pure derivation
([status-derivation.md](status-derivation.md)), so a restart or a missed watch event always re-derives
the same value.

## A read fault is a degradation, not a departure

`EnvironmentStore.get` answers `None` for a record that is absent **and** for one whose read faulted
— deliberately one answer ([metadata-repair.md](metadata-repair.md)). `has_record` is the
discriminator that separates them, a bare lock-free `stat` of the record path, and the invariant it
serves is stated with the reconciler's vanish arm
([change-reconciler.md](../surfaces/change-reconciler.md), D238). Three of its four callers are here.

**`list` answers an `EnvironmentListing`, not a bare list.** `items` carries every env it projected;
`unprojectable` carries the env-ids whose record is still on the share and whose projection faulted.
Both classes are missing from `items`, so a caller that only counts sees no difference — the class is
what a caller **diffing** what it holds against `items` needs, because a one-shot read fault must
otherwise read to it as a deletion. `GET /environments` carries the pair through as
`EnvironmentListResponse`, the one list route that does not answer the shared `ListResponse[T]`
envelope. `unprojectable` is never narrowed by the route's filters: an env that did not project
carries no field a filter could read.

The withhold is the last point at which the two classes are distinguishable, so `list` names every
env it withholds and the class it assigned — `warning` for unprojectable, `info` for absent. Nothing
downstream of it can still tell them apart.

**The env resource's two `read` routes split their `404` the same way** (D248). No record on the share is
`404 not-found`, its whole meaning; a record that is there and would not read is
`503 environment-unreadable`, retryable ([errors.md](../architecture/errors.md#the-catalog)). Both
`GET /environments/{envId}` and the `/state` stream that pushes the same snapshot raise it from one
helper in `app.py`, because the stream's connect snapshot is this same `get`
([env-state-stream.md](../surfaces/env-state-stream.md)).

## The samba capability mirrors a deployment-wide switch (D170)

`capabilities.samba.enabled` is the presence of the `controllerConfig.samba` block, and nothing else.
That block is the switch deciding whether the composer puts a samba sidecar in **every** env pod
([sidecars.md](../kubernetes/sidecars.md); the share itself is
[samba-work-share](../../../docs/platform/samba-work-share.md)), so mirroring its presence is what
makes the projection agree with the pod. It is deliberately **not** gated on status, pod readiness or
the manifest: the value is identical on every env in a snapshot, and a consumer that renders the share
applies its own reachability gate on top.

`sshd.enabled` mirrors `controllerConfig.sshd.enabled` on the same terms, and `codeTunnel.enabled`
with its `autoStart` mirrors `controllerConfig.codeTunnel` — but the resemblance stops at those
fields: each block's `state` and `url` ride beside them from source 4, so a block says both
"composed" and "up" and a consumer needs no reachability gate of its own
([ssh-transport.md](../../../docs/platform/ssh-transport.md)).

Its neighbours that read the manifest come from elsewhere and must not be assimilated to it:
`github`; `fleetAdmin`, which reads it **and** this deployment's own adapter reference — the
resolved answer, so an env that asked on a deployment that can hand it none projects `false` here
and takes the gap warning instead ([issues-channel.md](issues-channel.md)); and `capacityExempt`,
the manifest's key alone with no deployment half, `false` on every manifest-less env
([admission.md](../lifecycle/admission.md#a-capacity-exempt-env-holds-no-slot-d290)). The github
grant is **two-way**: a manifest source 2 could read answers it,
and every manifest-less env projects `none`. That is exact
for an env in [recovery mode](../lifecycle/recovery-mode.md), whose floor pod was composed at
`github: none`, and it under-reports the one whose `config.yaml` was deleted or went invalid *after*
compose — that pod holds its compose-time grant, which nothing records (D045). The residual is
accepted rather than guessed around: projecting a deployment default for a pod possibly composed at
`github: none` would claim a token it does not carry.

## The projection never claims a name the environment is not running

Source 2 is read **fresh off disk**, while the pod was composed from whatever that file said earlier.
The two can disagree — a mid-session edit, a catalog entry withdrawn from the deployment's config
under an untouched file, or an env on the recovery floor precisely because its file names something
the catalog does not hold. Composition produces no such state of its own: a dangling catalog-backed
name refuses the transition ([manifest-guards.md](../lifecycle/manifest-guards.md)). What the
projection guards is the divergence, and it resolves it in the **pod's** favour:

- `profile` → `_composed_profile_name`: the authored name if `config.profiles` holds it, otherwise
  `default_profile`. Absent and empty land on the default too, matching `ControllerConfig.profile`'s
  `name or default_profile`. `memory_limit` then comes from **that** profile, so the prospective
  size `/capacity` reports for a pod-less env is read from the profile its pod would actually be
  composed from. It is the **dev container's** limit alone, though, where a live pod's committed
  figure sums every container
  ([admission.md](../lifecycle/admission.md)) — the two are not the same number. Structurally, the
  fallback is also what makes `EnvironmentBuilder.build`'s deliberate `profiles[…]` subscript safe:
  without it the card raises `KeyError` for exactly the envs a dangling profile puts on the floor —
  the population for whom that card is the surface they read to fix it.
- each `services` entry → `_build_services` skips one `config.services` does not hold, for the same
  reason, and what survives is then filtered against the **pod**: a service is listed only when
  `LivePod.container_names` holds the container name composition emits for it — the catalog
  container's own `name` where its entry declares one, the service name otherwise. Re-deriving what
  the pod holds is not an option here, since deciding it takes a cluster read the projection
  deliberately never makes. An env with **no** pod is not filtered, there being no composition to
  disagree with; such an env claims neither `ready` nor a reachable port link.

**The projection re-derives nothing else.** It produces no issue of its own and never reads the
catalog Secret. It also diagnoses the divergence no further than answering around it — no cause is
attributed, an edit since bring-up and a withdrawn catalog entry being indistinguishable from here. A
`recovery` env is not this case at all: `_load_manifest` answers *absent* off the mode alone without
opening the file, so no services and no ports follow, and `repos` names the primary alone
([recovery-mode.md](../lifecycle/recovery-mode.md)).

The ordinary read-model caveat is the general form of the same rule: the manifest is read fresh while
the pod was composed earlier, so an edit — to `config.yaml` or to the controller catalog — moves the
card before it moves the pod, and only a [restart](../lifecycle/restart.md) closes it.
**Services are the exception**, being filtered against the pod:
one added since the pod was composed is not listed until the pod that runs it exists.

## `env-id` is the join key

Every controller-created object carries the two managed labels, `app.kubernetes.io/managed-by:
kubecoder` and `homelab.local/env-id: <env-id>` (`constants.env_labels`). The watch and every
reconstruction select on `MANAGED_SELECTOR`; per-env object names derive from the env-id (`naming.py`),
which is `<slug>-<6 hex>` — the slug from `owner/Name`, the hex for uniqueness — and is DNS-label-safe,
so it also forms the `<env-id>.<dnsSuffix>` name
([env-exposure.md](../kubernetes/env-exposure.md)). **A new per-env object must carry both labels or
it is invisible to the controller.** The one object that shares the env-id label and is deliberately
*not* the env's Service is the HTTPS-offload front Service — see
[https-offload.md](../kubernetes/https-offload.md) and [watch.md](watch.md).
