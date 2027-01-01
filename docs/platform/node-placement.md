# Node placement

The environments' share is a directory on one node's local storage, so KubeCoder's pods run on that
node: where a pod lands is decided by the storage anchor rather than by a hand-written
`nodeSelector`. A deployment can dedicate the node to KubeCoder with a taint, and then every pod
KubeCoder puts there must opt in.

The labels and the taint are the deployment's own and only ever reach KubeCoder as configuration.
The names on this page, under `example.com/`, are made up.

## The taint and the labels

The dedicated node carries one `NoSchedule` taint, `example.com/performance=high` here (D044), and
two node labels, `example.com/performance=high` and `example.com/storage=tank`. The second label is
the one that says which node holds the share.

The taint repels; the labels attract. The consequence for KubeCoder: **anything that must run on the
dedicated node needs a toleration for that taint, or it does not schedule.** The taint's effect is
`NoSchedule` only, so an already-running pod is never evicted by it.

## Who tolerates what, and what pins them

| Workload | Toleration | Placement |
| --- | --- | --- |
| controller Deployment | `example.com/performance=high:NoSchedule`, `Equal` | the PVC of the share it mounts |
| env pods | `example.com/performance=high:NoSchedule`, `Equal` | required node-affinity on both labels |
| bot Deployment | none | unpinned |
| MCP adapter Deployment | none | unpinned |

The controller tolerates that one taint and no other (D050). It has no choice of node anyway — the
PVC decides — but a blanket `- operator: Exists` would also tolerate
`node.kubernetes.io/unschedulable`, and then a cordon would not hold it back: a drain that evicts
the controller would see the replacement schedule straight back onto the node cordoned seconds
earlier and run its startup passes mid-drain, while the env pods around it are still being evicted.
Its boot stuck-env pass brings the envs it finds pod-less straight back (D215), and every eviction
it then watches reads as planned and is brought back on the next tick (D154) — starts issued onto a
node that is being emptied, whose pods cannot schedule past the cordon and wedge `Unschedulable`
into `error`. That is the one state the drain-recovery pass is written to assume cannot happen.
Naming the taint makes the cordon bite: the replacement stays Pending until uncordon, as every env
pod already does. The toleration is the chart's, on the controller Deployment.

Env pods carry the exact-match toleration *and* required node-affinity on both labels, so they state
both halves of the opt-in explicitly: they want the node that holds the share and is
high-performance. Both come from `controllerConfig.placement`.

The bot and the MCP adapter are unpinned (D039, D151) — no toleration, no affinity, no mount of the
share. They are pure REST clients of the controller Service and touch no node-local storage, so they
schedule anywhere in the cluster.

## Placement anchors on the storage, not a nodeSelector (D039)

The controller mounts the share through a PVC that pre-binds, by `volumeName`, to a local
PersistentVolume the deployment provides. That PV carries a **required** `kubernetes.io/hostname`
node-affinity naming the node that holds the storage. A local volume exists only on its own node, so
mounting the claim *is* the placement decision. No node name and no `nodeSelector` is written on the
controller anywhere.

Env pods do **not** mount that PVC; they `hostPath`-mount subdirectories of the same share
([mounts.md](../../controller/docs/kubernetes/mounts.md)). A `hostPath` pins nothing, so for env
pods the stamp is the only thing that places them.

## The stamp is configuration, so nothing hardcodes the node

`PodComposer._affinity` renders `placement.nodeAffinity` into one required node-selector term set and
`_tolerations` copies `placement.tolerations` through verbatim, both straight from
`controllerConfig` — repointing the labels repoints placement with no code change
([pod-composition.md](../../controller/docs/kubernetes/pod-composition.md)).

Two other sites read placement rather than a node name. The controller learns which node it is on
from the Downward API (`KUBECODER_NODE_NAME` ← `spec.nodeName`), and `CapacityService` resolves the
node a new env would land on by matching the configured affinity labels against live `Node`
metadata — which is what makes the per-node admission cap (`controllerConfig.nodes.<node>`) follow
the labels instead of a literal.

Those two reads meet on the `/capacity` view, which states the admission count and cap for the
controller's **own** node while the gate refuses on the node it resolves
([admission.md](../../controller/docs/lifecycle/admission.md)). They agree because both point at the
node holding the share — the controller through its PV's required hostname affinity above, the gate
through the placement labels — and by configuration rather than by a shared lookup, so repointing
one without the other is what would split them.
