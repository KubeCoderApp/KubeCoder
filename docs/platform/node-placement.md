# Node placement

KubeCoder runs on a single dedicated node, `srvk8s4`, and placement is anchored on storage, not on a
hand-written `nodeSelector`.

## The dedicated node

`srvk8s4` carries a `NoSchedule` taint, `homelab.local/performance=high` (D044) — it reserves the
homelab's best hardware for KubeCoder. The standard dedicated-node pattern applies: the taint repels
everything that doesn't opt in, and node labels attract the pods that should land there. It is cheap
because most homelab infrastructure DaemonSets already tolerate every taint.

The consequence every KubeCoder pod must respect: **the controller and every env pod must carry a
matching toleration** for the performance taint, or they will not schedule. The exact toleration
snippet lives with the chart.

## Placement anchors on the storage, not a nodeSelector

Pods are placed by the node-affinity of the ZFS storage share (`static-zfs-pv`), not by a manual
`nodeSelector` (D039). The storage *is* the placement anchor: the controller and env pods must run
where the zpool is, so pinning on that one fact keeps the model simple and keeps placement and
storage from drifting apart. (D039 originally also carried a "no taint" stance; that half is
superseded by D044's dedicated-node taint — the storage-affinity anchor stands.)

The per-component placement (D050):

- **controller** — tolerates the performance taint and is pinned via its PVC on the durable share; it
  just needs to be where the zpool is.
- **env pods** — carry both the storage node-affinity and the performance toleration, so they
  explicitly want the node that holds the share *and* is high-performance.
- **bot** — **unpinned**: no affinity, no toleration. It touches no storage and can schedule
  anywhere.

The label keys are configuration, so repointing the labels repoints placement without a code change.
