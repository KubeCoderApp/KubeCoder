# Node placement

The environments' share is a directory on one node's local storage, so the controller and the
environments run on that node. On a cluster of one node nothing has to say so. On a larger one the
storage and two labels do, and a deployment can dedicate the node to KubeCoder with a taint, and then
every pod KubeCoder puts there must opt in.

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
| controller Deployment | `example.com/performance=high:NoSchedule`, `Equal` | [the share it mounts](#the-controller-goes-where-the-share-is-d039) |
| env pods | `example.com/performance=high:NoSchedule`, `Equal` | required node-affinity on both labels |
| bot Deployment | none | unpinned |
| MCP adapter Deployment | none | unpinned |

The controller tolerates that one taint and no other (D050). It has no choice of node anyway, but a
blanket `- operator: Exists` would also tolerate
`node.kubernetes.io/unschedulable`, and then a cordon would not hold it back: a drain that evicts
the controller would see the replacement schedule straight back onto the node cordoned seconds
earlier and run its startup passes mid-drain, while the env pods around it are still being evicted.
Its boot stuck-env pass brings the envs it finds pod-less straight back (D215), and every eviction
it then watches reads as planned and is brought back on the next tick (D154) — starts issued onto a
node that is being emptied, whose pods cannot schedule past the cordon and wedge `Unschedulable`
into `error`. That is the one state the drain-recovery pass is written to assume cannot happen.
Naming the taint makes the cordon bite: the replacement stays Pending until uncordon, as every env
pod already does. That is why the chart's `controller.toleration` holds a single one, and is empty by
default.

Env pods carry the exact-match toleration *and* required node-affinity on both labels, so they state
both halves of the opt-in explicitly: they want the node that holds the share and is
high-performance. Both come from `controllerConfig.placement`.

The bot and the MCP adapter are unpinned (D039, D151) — no toleration, no affinity, no mount of the
share. They are pure REST clients of the controller Service and touch no node-local storage, so they
schedule anywhere in the cluster.

## The controller goes where the share is (D039)

What puts the controller on the node with the share is how its pod mounts it:

- **By a claim.** The PVC binds to a local PersistentVolume the deployment provides, which carries a
  **required** `kubernetes.io/hostname` node-affinity naming the node that holds the storage. A local
  volume exists only on its own node, so mounting the claim *is* the placement decision, and no node
  name and no `nodeSelector` is written on the controller.
- **By the directory itself**, a `hostPath`, which pins nothing. So the chart, which mounts it that way
  unless it is given a claim, puts the labels of `placement.nodeAffinity` on the controller's
  Deployment as its `nodeSelector`. Without labels nothing pins the controller, which is right on a
  single node alone.

Env pods never mount a claim; they `hostPath`-mount subdirectories of the same share
([mounts.md](../../controller/docs/kubernetes/mounts.md)). So the stamp is the only thing that places
them.

## The stamp is configuration, so nothing hardcodes the node

`PodComposer._affinity` renders `placement.nodeAffinity` into one required node-selector term set and
`_tolerations` copies `placement.tolerations` through verbatim, both straight from
`controllerConfig` — repointing the labels repoints placement with no code change
([pod-composition.md](../../controller/docs/kubernetes/pod-composition.md)).

`CapacityService` resolves the node a new env would land on by matching the same labels against live
`Node` metadata, which is what makes the per-node admission cap (`controllerConfig.nodes.<node>`)
follow the labels instead of a literal. The `/capacity` view states the count and cap of the
controller's **own** node instead
([admission.md](../../controller/docs/lifecycle/admission.md)). The two agree because both point at
the node holding the share, and by configuration rather than by a shared lookup, so repointing one
without the other is what would split them.

## Without labels, the controller's own node (D318)

With `placement.nodeAffinity` empty, every environment runs on the node the controller runs on. That
node holds the share, so a single node needs no label and no name in the configuration. The
controller learns the name from the Downward API (`KUBECODER_NODE_NAME` ← `spec.nodeName`), and the
gate and the composer both take it from there.

`_affinity` then matches the node object by its name, a required `matchFields` term on
`metadata.name`:

- **Not `spec.nodeName`**, which goes round the scheduler: a cordon and a `NoSchedule` taint hold as
  they do under labels. `placement.tolerations` is stamped either way.
- **Not the label `kubernetes.io/hostname`**, whose value can differ from the node's name.

A controller that was not told its node refuses every create, start, restart and reset under an empty
placement, and composes as ever under a labelled one. It starts all the same, since nothing checks the
variable at startup.
