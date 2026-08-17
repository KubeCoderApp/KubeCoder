# Node placement

KubeCoder runs on `srvk8s4`, a node dedicated to it by a taint. Every pod KubeCoder puts there must
opt in, and where a pod lands is decided by the ZFS storage anchor rather than by a hand-written
`nodeSelector`.

## The taint and the labels

`srvk8s4` carries one `NoSchedule` taint, `homelab.local/performance=high` (D044), and two node
labels, `homelab.local/performance=high` and `homelab.local/storage=zpool5`. All three are declared
together in `../Ansible/ansible/inventories/prd/host_vars/srvk8s4.yml` (`k8s_node_taints`,
`k8s_node_labels`) and reconciled from the elected primary by
`ansible/roles/microk8s/tasks/taints.yml`. The reconcile is **additive** — `kubectl taint
--overwrite` sets the declared taint by key and leaves every other taint in place, so Kubernetes'
own node-condition taints and a cordon's unschedulable flag survive an Ansible run.

The taint repels; the labels attract. The consequence for KubeCoder: **anything that must run on
`srvk8s4` needs a toleration for that taint, or it does not schedule.** The taint's effect is
`NoSchedule` only, so an already-running pod is never evicted by it.

## Who tolerates what, and what pins them

| Workload | Toleration | Placement |
| --- | --- | --- |
| controller Deployment | `- operator: Exists` — every taint | the ZFS PVC it mounts |
| env pods | `homelab.local/performance=high:NoSchedule`, `Equal` | required node-affinity on both labels |
| bot Deployment | none | unpinned |
| MCP adapter Deployment | none | unpinned |

The controller tolerates **all** taints rather than naming this one (D050): what the node happens to
carry is immaterial to it, because it has no choice of node anyway — the PVC decides. The snippet is
the `tolerations:` block at the top of the chart's `templates/controller-deployment.yaml`.

Env pods carry the exact-match toleration *and* required node-affinity on both labels, so they state
both halves of the opt-in explicitly: they want the node that holds the share and is
high-performance. Both come from `controllerConfig.placement` in the chart's `values.yaml`.

The bot and the MCP adapter are unpinned (D039, D151) — no toleration, no affinity, no ZFS mount.
They are pure REST clients of the controller Service and touch no node-local storage, so they
schedule anywhere in the cluster.

## Placement anchors on the storage, not a nodeSelector (D039)

The controller mounts `kubecoder-<stage>-zfs-pvc`, which pre-binds by `volumeName` to the local
PersistentVolume `kubecoder-<stage>-zfs-pv`. That PV is Terraform-owned — the `static-zfs-pv` module
(`../HelmCharts/terraform-modules/static-zfs-pv/main.tf`), invoked for KubeCoder from
`../HelmCharts/configs/prd/kubecoder/_shared/infrastructure.tf` — and carries a **required**
`kubernetes.io/hostname` node-affinity naming the node that holds `zpool5`. A local volume exists
only on its own node, so mounting the claim *is* the placement decision. No node name and no
`nodeSelector` is written on the controller anywhere.

Env pods do **not** mount that PVC; they `hostPath`-mount subdirectories of the same dataset
([mounts.md](../../controller/docs/kubernetes/mounts.md)). A `hostPath` pins nothing, so for env pods
the stamp is the only thing that places them.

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
node holding `zpool5` — the controller through its PV's required hostname affinity above, the gate
through the `homelab.local/storage` placement label — and by configuration rather than by a shared
lookup, so repointing one without the other is what would split them.
