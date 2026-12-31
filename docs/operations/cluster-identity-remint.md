# Re-minting KubeCoder's cluster identities

Every KubeCoder environment's `kubectl` rests on **two ServiceAccounts per cluster and their
long-lived tokens**, minted by hand and reconciled by nothing: no chart in `/work/KubeCoderDeploy`
renders them and no Ansible role applies them — `/work/Ansible` only describes them in prose. A
cluster rebuild, or anyone deleting them, drops cluster access for the whole fleet.
This page is the way back — from nothing to every environment's `~/.kube` working again, on both
clusters.

It supersedes the K1 recipe in
`../KubeCoderSpecs/slices/completed/012_readonly_kubeconfig/overview.md`, whose runnable line mints
a **bounded** token and whose write binding no longer exists under the name it gives. That record is
history and is not edited; what follows is what is deployed.

## First: you cannot use KubeCoder to fix KubeCoder

If the cluster being rebuilt is the one hosting KubeCoder, the controller cannot use its own
credential to repair itself — that credential is what is missing. The same holds for every
environment: the kubeconfigs the `iac` sidecar mounts are exactly the files this procedure produces,
so [live-verification.md](live-verification.md)'s access spine is unavailable until the last step
lands.

The bootstrap path is **`sudo microk8s kubectl` over SSH on a node** — any of the prd cluster's
`srvk8s*` nodes, and `srvk8sdev` for the dev cluster (the SSH invocation, with the homelab's host-key
and identity flags, is in `/work/Ansible/docs/live-infra-access.md`). Every `kubectl` below runs that
way, or under any other admin credential that survived, against the cluster whose half is being
restored.

## What is deployed

Two clusters, and **they are not mirror images**. Restoring one's shape onto the other over-grants
on one side and under-grants on the other.

| In `kube-system` unless noted | prd cluster | dev cluster |
| --- | --- | --- |
| ServiceAccount `kubecoder-ro` | yes | yes |
| ServiceAccount `kubecoder-rw` | yes | yes |
| Read binding | ClusterRoleBinding `kubecoder-ro-read` → ClusterRole `kubecoder-ro-read` | the same, and nothing more |
| Write in `development` | RoleBinding `development/kubecoder-dev-edit` → `edit`, subject `kubecoder-ro` | **does not exist** |
| Write binding | ClusterRoleBinding `kubecoder-rw-admin` → `cluster-admin` | ClusterRoleBinding `kubecoder-rw-edit` → `edit`, not `cluster-admin` |
| Token Secrets | `kubecoder-ro-token`, `kubecoder-rw-token` — both `type: kubernetes.io/service-account-token`, annotated `kubernetes.io/service-account.name` | same two, same type and annotation |
| Their data keys | `ca.crt`, `namespace`, `token` | `namespace`, `token` — **no `ca.crt`** |

No other binding names `kubecoder-ro` on either cluster. Its read role is
[`kubecoder-ro-read.yaml`](kubecoder-ro-read.yaml), one manifest for both clusters: get, list and
watch on every resource in every API group it names — every readable group either cluster served
when it was written — cluster-scoped resources and RBAC objects included, **except** core `secrets`
and the six subresources that open a channel into a workload rather than read an object:
`nodes/proxy`, `pods/proxy`, `services/proxy`, `pods/exec`, `pods/attach`, `pods/portforward`. A
group a cluster gains later reads Forbidden until the manifest names it ([Verifying the finished
state](#verifying-the-finished-state)). The role holds no write verb. prd's `development`
RoleBinding is the one write `kubecoder-ro` carries, and through `edit` it reads that namespace's
Secrets too.

Those identities back three kubeconfigs, and **neither cluster's half is optional**: the base file
merges both clusters, and one write file is minted entirely against dev.

| Catalog key | File | Contexts | Identity |
| --- | --- | --- | --- |
| `kubeconfig` | `~/.kube/config` | `dev` + `prd`, current `prd` | `kubecoder-ro` on **both** clusters |
| `kubeconfig-dev-write` | `~/.kube/config-dev-write` | `dev` | the **dev** cluster's `kubecoder-rw` |
| `kubeconfig-prd-write` | `~/.kube/config-prd-write` | `prd` | the **prd** cluster's `kubecoder-rw` |

The apiserver address each context points at is the one value in this procedure that **no cluster
read yields** — it is how the fleet addresses the apiserver, not how the node you are standing on
does — so it is written down here:

| Cluster | `server` | Where it comes from |
| --- | --- | --- |
| prd | `https://10.1.0.37:16443` | the four-node cluster's API VIP (`ansible/inventories/prd/group_vars/all/vips.yml`), by address: under its name, `kubernetes-api.home`, the VIP presents a homelab-CA certificate that the cluster CA below does not verify |
| dev | `https://10.1.3.3:16443` | srvk8sdev, the dev cluster's only node |

Which files exist and what each grants is this deployment's declaration —
`controllerConfig.kubeconfigs` in `/work/KubeCoderDeploy/chart/values.yaml` (D085) — so read
that list before assuming this table is still the whole set.

## 1. The ServiceAccounts — identical on both clusters

```bash
kubectl create serviceaccount kubecoder-ro -n kube-system
kubectl create serviceaccount kubecoder-rw -n kube-system
```

## 2. The bindings — one recipe per cluster, not one run twice

The read role and its binding come from the manifest; the `apply` lines run from a KubeCoder
checkout's root. A node's `sudo microk8s kubectl` has no checkout to read: stream the file in with
`kubectl apply -f -`, as the dev block of the next section does.

prd:

```bash
kubectl apply -f docs/operations/kubecoder-ro-read.yaml
kubectl create rolebinding kubecoder-dev-edit -n development \
  --clusterrole=edit --serviceaccount=kube-system:kubecoder-ro
kubectl create clusterrolebinding kubecoder-rw-admin \
  --clusterrole=cluster-admin --serviceaccount=kube-system:kubecoder-rw
```

dev:

```bash
kubectl apply -f docs/operations/kubecoder-ro-read.yaml
kubectl create clusterrolebinding kubecoder-rw-edit \
  --clusterrole=edit --serviceaccount=kube-system:kubecoder-rw
```

Do not add the `development` RoleBinding on dev and do not widen dev's `kubecoder-rw` to
`cluster-admin`: `cluster-admin` on prd is the deliberate grant `~/.kube/config-prd-write` is
documented to carry, and the dev-side widening was never made.

### The read role on a cluster that is running

The manifest is also applied to a live cluster — to move it onto the role, and again whenever the
manifest changes. Apply first, then retire the bindings the role replaced — `kubecoder-ro-view` →
`view` on both clusters, and on prd `kubecoder-ro-argocd` → ClusterRole `kubecoder-ro-argocd` — so
`kubecoder-ro` is never without its reads. Every line is a no-op once it has nothing left to do, so
the block serves either cluster and any re-run.

prd, from a KubeCoder environment, where `~/.kube/config-prd-write` is `cluster-admin`:

```bash
kubectl --kubeconfig ~/.kube/config-prd-write apply -f docs/operations/kubecoder-ro-read.yaml
kubectl --kubeconfig ~/.kube/config-prd-write delete clusterrolebinding \
  kubecoder-ro-view kubecoder-ro-argocd --ignore-not-found
kubectl --kubeconfig ~/.kube/config-prd-write delete clusterrole kubecoder-ro-argocd --ignore-not-found
```

dev: no credential an environment holds can write ClusterRoles there — dev's `kubecoder-rw` is
`edit` — so the same three lines run on srvk8sdev over SSH, with the option pile of
`/work/Ansible/docs/live-infra-access.md`, from a machine holding both checkouts and the `ansible`
key:

```bash
cd /work/Ansible/ansible
dev_kubectl() {
  ssh -o UserKnownHostsFile=files/known_hosts.d/homelab -o GlobalKnownHostsFile=/dev/null \
    -o HostKeyAlgorithms=ssh-ed25519-cert-v01@openssh.com,ssh-ed25519 \
    -o IdentityFile=~/.ssh/id_ed25519_ansible -o IdentitiesOnly=yes \
    ansible@srvk8sdev sudo microk8s kubectl "$@"
}
dev_kubectl apply -f - < /work/KubeCoder/docs/operations/kubecoder-ro-read.yaml
dev_kubectl delete clusterrolebinding kubecoder-ro-view kubecoder-ro-argocd --ignore-not-found
dev_kubectl delete clusterrole kubecoder-ro-argocd --ignore-not-found
```

Under any other admin credential for dev, the prd block with that kubeconfig in place of
`~/.kube/config-prd-write` does the same. Either way, finish with "Verifying the finished state"
against the cluster.

## 3. The tokens — the non-expiring kind, on both clusters

Both clusters carry annotated `service-account-token` Secrets rather than bounded
`kubectl create token` output. Recreate them in that form: a token minted with `--duration` expires
on its own, and the fleet loses cluster access again a year later with nothing in the cluster to say
why.

```bash
for sa in ro rw; do
  kubectl apply -f - <<EOF
apiVersion: v1
kind: Secret
metadata:
  name: kubecoder-$sa-token
  namespace: kube-system
  annotations:
    kubernetes.io/service-account.name: kubecoder-$sa
type: kubernetes.io/service-account-token
EOF
done
```

The token controller fills `token` asynchronously — wait for it before reading:

```bash
kubectl -n kube-system wait --for=jsonpath='{.data.token}' secret/kubecoder-ro-token --timeout=60s
kubectl -n kube-system wait --for=jsonpath='{.data.token}' secret/kubecoder-rw-token --timeout=60s
```

## 4. Reassemble the three kubeconfigs

**The CA changes on a rebuild**, so this is never a token-only swap: every file gets a fresh
`certificate-authority-data` alongside its new token.

Collect per cluster, on that cluster, and carry the two sets forward as `DEV_*` and `PRD_*` —
that is how the assembly below names them. `certificate-authority-data` wants base64, which is what
the `base64 -w0` below produces — the ConfigMap it reads holds plain PEM:

```bash
RO_TOKEN=$(kubectl -n kube-system get secret kubecoder-ro-token -o jsonpath='{.data.token}' | base64 -d)
RW_TOKEN=$(kubectl -n kube-system get secret kubecoder-rw-token -o jsonpath='{.data.token}' | base64 -d)
CA=$(kubectl -n kube-system get configmap kube-root-ca.crt -o jsonpath='{.data.ca\.crt}' | base64 -w0)
SERVER=https://10.1.0.37:16443   # prd; dev is https://10.1.3.3:16443
```

`SERVER` is set from the table above, not read: do not lift it out of the kubeconfig you are
bootstrapping under, which is one node's own admin config. Every other value in the block comes
from the cluster being restored.

Hold the table against the leaf before you use it. The leaf lives in OpenBao, outside both
clusters, so a rebuild leaves the addresses the fleet runs on in it (`bao` access as in step 5):

```bash
bao kv get -field=kubeconfig kv/eso/prd/kubecoder/prd/catalog | grep server:
```

One `server:` line per cluster. A line that differs from the table means an address moved after the
table was written: settle which is right before step 5 overwrites the leaf. A stale address that
still answers fails nothing, so nothing later catches it.

The `kube-root-ca.crt` ConfigMap is the CA source that works on **both** clusters. prd's token
Secrets also carry a `ca.crt` key holding the same certificate already base64-encoded; dev's do not,
so a recipe that reads `{.data.ca\.crt}` off the *Secret* silently produces an empty CA on dev.

The base `kubeconfig` merges the two clusters' `kubecoder-ro` credentials into one file, current
context `prd`:

```bash
cat > config <<EOF
apiVersion: v1
kind: Config
clusters:
  - {name: dev, cluster: {server: $DEV_SERVER, certificate-authority-data: $DEV_CA}}
  - {name: prd, cluster: {server: $PRD_SERVER, certificate-authority-data: $PRD_CA}}
users:
  - {name: kubecoder-ro-dev, user: {token: $DEV_RO_TOKEN}}
  - {name: kubecoder-ro-prd, user: {token: $PRD_RO_TOKEN}}
contexts:
  - {name: dev, context: {cluster: dev, user: kubecoder-ro-dev}}
  - {name: prd, context: {cluster: prd, user: kubecoder-ro-prd}}
current-context: prd
EOF
```

Each write file is the same document with a single cluster, user and context — that cluster's
`server` and CA, its **`kubecoder-rw`** token, and `current-context` set to it:

```bash
cat > config-dev-write <<EOF
apiVersion: v1
kind: Config
clusters:
  - {name: dev, cluster: {server: $DEV_SERVER, certificate-authority-data: $DEV_CA}}
users:
  - {name: kubecoder-rw-dev, user: {token: $DEV_RW_TOKEN}}
contexts:
  - {name: dev, context: {cluster: dev, user: kubecoder-rw-dev}}
current-context: dev
EOF
```

`config-prd-write` is that file with `dev` → `prd` throughout and prd's `server`, CA and `RW_TOKEN`.

## 5. Write both catalog leaves

The catalog is declared **per stage, in two leaves** — `eso/prd/kubecoder/prd/catalog` and
`eso/prd/kubecoder/dev/catalog` — each extracted whole into a `kubecoder-secret-catalog` Secret in
its own namespace ([secrets.md](../conventions/secrets.md)). Both leaves carry all three kubeconfig
keys, holding the same three files: the identities are per *cluster*, and both KubeCoder stages run
against the same pair. Writing one leaf leaves the other stage's environments broken.

Neither leaf is kubeconfig-only — the deployment's other catalog keys sit beside them — so `patch`,
never `put`: `bao kv put` replaces a leaf whole and destroys every other key in it.

`bao` runs where OpenBao access is given: the Ansible project's environment after
`. scripts/bao-login.sh` in `/work/Ansible`, or a host with `/usr/bin/bao`
(`/work/Ansible/docs/runbooks/openbao.md`). No other environment is meant to reach OpenBao.

```bash
for stage in prd dev; do
  bao kv patch kv/eso/prd/kubecoder/$stage/catalog \
    kubeconfig=@config \
    kubeconfig-dev-write=@config-dev-write \
    kubeconfig-prd-write=@config-prd-write
done
```

ESO re-materialises each `kubecoder-secret-catalog` on its 1h refresh; to take it immediately,
annotate the ExternalSecret in both namespaces:

```bash
kubectl -n kubecoder-prd annotate externalsecret kubecoder-secret-catalog \
  force-sync="$(date +%s)" --overwrite
kubectl -n kubecoder-dev annotate externalsecret kubecoder-secret-catalog \
  force-sync="$(date +%s)" --overwrite
```

## 6. Restart the env pods

A rewritten catalog key reaches a running environment only when its pod is replaced — the keys are
`subPath`-mounted into `~/.kube` once at pod start and the kubelet never refreshes them
([secrets-and-kubeconfig.md](../../controller/docs/kubernetes/secrets-and-kubeconfig.md), D085).

Once ESO has written the new files into a stage's Secret, restarting that stage's controller
replaces them all: a starting controller restarts every running environment that holds a changed
kubeconfig
([secrets.md](../conventions/secrets.md#a-changed-value-reaches-a-running-environment-at-the-controllers-next-start-d312)).

```bash
kubectl -n kubecoder-prd rollout restart deployment/kubecoder-controller
kubectl -n kubecoder-dev rollout restart deployment/kubecoder-controller
```

A single environment goes through KubeCoder's own restart verb, `POST /environments/{envId}/restart` —
the Telegram bot's restart control and the MCP adapter's `restart` tool both front it
([restart.md](../../controller/docs/lifecycle/restart.md)). **`kubectl delete pod` is not a
restart**: the controller creates an env's pod on start and nothing recreates a deleted one, so that
reading leaves every environment *stopped* — right files, no running fleet. Environments that are
already stopped need nothing here; they pick the new files up on their next start.

## Verifying the finished state

Read-only throughout; the output it expects is the inventory above. The procedure itself is never
rehearsed: recreating cluster identities on a working cluster to prove a document is not worth the
risk.

`kubecoder-ro` reads RBAC objects, so the default kubeconfig takes the inventory on either cluster —
the lines below for prd, then again with `--context dev`. Only the token Secrets need a write
credential: `~/.kube/config-prd-write` on prd, `~/.kube/config-dev-write` on dev.

```bash
kubectl --context prd -n kube-system get sa kubecoder-ro kubecoder-rw
kubectl --context prd get clusterrolebindings,rolebindings -A \
  -o custom-columns='KIND:.kind,NAMESPACE:.metadata.namespace,NAME:.metadata.name,ROLE:.roleRef.name,SUBJECTS:.subjects[*].name' \
  | grep -E 'KIND|kubecoder-r[ow]'
kubectl --kubeconfig ~/.kube/config-prd-write -n kube-system get secret kubecoder-ro-token kubecoder-rw-token \
  -o custom-columns=NAME:.metadata.name,TYPE:.type
```

The bindings listed are the inventory's and no others: on prd `kubecoder-ro-read` →
`kubecoder-ro-read` and `development/kubecoder-dev-edit` → `edit` for `kubecoder-ro`, and
`kubecoder-rw-admin` → `cluster-admin` for `kubecoder-rw`; on dev `kubecoder-ro-read` and
`kubecoder-rw-edit` → `edit`. Both Secrets are `kubernetes.io/service-account-token`.

`kubecoder-ro`'s read grant, by its effect under the default kubeconfig — once per cluster:

```bash
ctx=prd   # then again with ctx=dev
kubectl --context $ctx top nodes                          # succeeds
kubectl --context $ctx get pv                             # succeeds
kubectl --context $ctx auth can-i get secrets -A          # no
kubectl --context $ctx auth can-i create deployments -A   # no
for r in nodes/proxy pods/proxy services/proxy pods/exec pods/attach pods/portforward; do
  kubectl --context $ctx auth can-i get "${r%/*}" --subresource="${r#*/}" -A
done                                                      # no, six times
kubectl --context $ctx api-resources --verbs=list -o name | while read -r r; do
  kubectl --context $ctx auth can-i list "$r" -A >/dev/null || echo "$r"
done                                                      # secrets, and nothing else
```

The last loop is the coverage check, and it is how a cluster is caught outgrowing the manifest: any
name besides `secrets` is a resource the role does not reach — a new API group, which an operator's
CRDs bring, or a new core resource, which a Kubernetes upgrade brings. Run it after either. Add the
group to the manifest's second rule, or the core resource to its first, and re-apply per "The read
role on a cluster that is running". The second rule's `resources: ["*"]` matches subresources too,
so read a new group's first: `kubectl get --raw /apis/<group>/<version>` lists them. When one opens
a channel into a workload (a `console`, `vnc` or `exec`-like subresource), give that group a rule of
its own that names its resources instead. A core subresource an upgrade adds is not in `api-resources`:
`kubectl get --raw /api/v1` lists each one with its verbs.

The writes, by their effect, using each credential itself:

```bash
kubectl --context prd auth can-i create deployments -n development  # yes — `edit`
kubectl --context prd auth can-i get secrets -n development         # yes — `edit` includes Secrets
kubectl --context dev auth can-i create deployments -n development  # no  — no RoleBinding on dev

KUBECONFIG=~/.kube/config-dev-write kubectl auth can-i create deployments -n default  # yes
KUBECONFIG=~/.kube/config-dev-write kubectl auth can-i get secrets -n kube-system     # yes
KUBECONFIG=~/.kube/config-dev-write kubectl auth can-i list nodes                     # no — `edit`
KUBECONFIG=~/.kube/config-dev-write kubectl auth can-i delete namespaces              # no — `edit`
```

The three files reaching a restarted environment is the last check: `~/.kube` holds exactly the
granted set, so `ls ~/.kube` plus a `kubectl --context dev` and a `kubectl --context prd` read from
inside an env pod closes the loop.
