# Secret checksums — how a changed secret reaches a running env (D312)

A pod reads most of its secrets once, as its containers start, so a running env goes on with the
value it started with after that value has changed. Every env pod therefore carries a checksum of each
such value, and a starting controller restarts the running envs whose pod did not start with what the
cluster holds now. The others stay up. `secret_checksums.py` makes and compares the checksums; the
restart itself — its gates, its stop → start, its failures — is the boot pass's
([upgrade-roll.md](../lifecycle/upgrade-roll.md)).

**The controller looks when it starts, and at no other moment.** Nothing watches a Secret, so a
renewed value reaches the running envs once the controller has been restarted, by a deploy or by
whoever renewed it.

## What counts

`live.start_secret_references` walks a pod's containers, init containers included, for each value one
of them reads only at its start:

- a variable's **`secretKeyRef`** — the catalog keys on the dev container and on a service sidecar,
  and the `fleetAdmin` bearer;
- an **`envFrom`** Secret, which stands for every key it holds — the samba credential;
- a Secret volume's file mounted by **`subPath`** — the kubeconfigs.

Two things are left out. A Secret volume mounted whole is refreshed in place by the kubelet, so a key
under `secretFiles` restarts nothing ([secrets-and-kubeconfig.md](secrets-and-kubeconfig.md#secret-files-d279)).
And the env's own control Secret holds values the controller mints once and keeps.

**The pod is asked, not the manifest.** A reference that a catalog container's own YAML brings along
counts too, and an edit of `.kubecoder/config.yaml` is no changed secret: it goes on waiting for a
[restart](../lifecycle/restart.md), whatever caused that restart.

## The checksum gives nothing away

The checksums stand on the pod as the annotation `kubecoder.local/secret-checksums`, a JSON object
from Secret name to key to checksum; a pod that reads no such value carries `{}`. Whoever can read a
pod can read them, and a deployment may hand every env a kubeconfig that reads every pod. A plain hash
would let such a reader test a guess, and a password somebody typed is guessable. So each checksum is
an **HMAC-SHA256** under a random key of the env's own, `checksumKey` in its control Secret, which no
container receives. The Secret's name and the key are signed along with the value, so two references
that hold one value do not show it either.

**This is the one place the controller reads a Secret's value that is not its own**, and it keeps
nothing but the checksum. No value, checksum or checksum key reaches a log line: a change is logged as
`<Secret>/<key>`, and a read that failed as its HTTP status or its exception's type, because an
exception's text can quote what it failed on.

## The bring-up stamps the pod

`_bring_up` calls `stamp_secret_checksums` once the pod is composed and before it applies anything,
for the recovery floor's pod like any other. A value that cannot be read costs its own checksum and a
warning, never the bring-up.

Reading ahead of the create settles which way a race falls: a value that changes before the containers
resolve it leaves the pod with the older checksum, which costs one restart too many and misses none.
The checksum is of what the API server answered, though, and not of what the kubelet handed the
container. Where the node still resolved the older value, the pod counts as current until the next
change.

## What the pass takes for a change

`changed_secrets` compares each value the running pod names with what the cluster holds now:

| Finding | Counts as |
| --- | --- |
| the checksums differ | changed |
| the pod has no checksum of the value: it carries no annotation, the bring-up could not read the value, or an `envFrom` Secret has gained the key since | changed — the restart gives it one |
| the Secret or the key cannot be read, a key an `envFrom` Secret has lost since the start included | unchanged, with a warning naming it |
| the env's control Secret cannot be read, or holds no `checksumKey` while the pod carries checksums | every value unchanged, with a warning |

What cannot be compared leaves the env up, because one unreadable Secret would otherwise restart every
env that names it. The new pod carries the checksums of what it started with, so a change costs one
restart however often the controller starts after it.
