# The homelab implementation

What the operator's estate plugs into each of KubeCoder's pluggable and optional slots. **None of
this is a requirement of the product** — it is one implementation, and the inventory that says which
slots are genuinely required is [dependencies.md](dependencies.md). Read this page to understand the
running deployment, or to tell a homelab artifact apart from a real dependency.

Four sibling repos hold KubeCoder's part of it: **`/work/KubeCoderDeploy`** (the chart, each stage's
config, and the Terraform beside them, which Argo CD syncs to both stages —
[deploy-operations.md](../operations/deploy-operations.md)), **`/work/DockerImages`** (the dev,
toolchain, samba and `terraform-backend-git` images), **`/work/Ansible`** (the node), and
**`/work/KubeCoderConfig`** (the Claude Code plugin marketplace whose skills and agents reach an
environment as operator content — [operator-skills.md](operator-skills.md)). A change landing in
one of them follows [cross-repo-tasks.md](../conventions/cross-repo-tasks.md). The homelab services
KubeCoder leans on — MetalLB, nginxmanager, dnsmasq — are charts of their own in
`pvginkel/HelmCharts`, which held KubeCoder's chart too until `dedddb9` deleted it.

## What fills each slot

| Slot | Homelab implementation | Where it is configured |
| --- | --- | --- |
| Kubernetes distribution | MicroK8s — Kubernetes `v1.35.6`, containerd `2.1.6` ([cluster-quirks.md](cluster-quirks.md)) | `/work/Ansible/ansible/roles/microk8s/` |
| The node | `srvk8s4`, dedicated: labels `homelab.local/performance=high` + `homelab.local/storage=zpool5`, and a matching `NoSchedule` taint (D044) | `/work/Ansible/ansible/inventories/prd/host_vars/srvk8s4.yml`'s `k8s_node_labels`, `k8s_node_taints` |
| Filesystem behind the share | ZFS `zpool5`; datasets `/zpool5/kubecoder` (prd) and `/zpool5/kubecoder-dev` (dev), quota-bound (D180) | `/work/KubeCoderDeploy/terraform/storage.tf`, with each stage's `config/<stage>/terraform.tfvars` ([stages.md](../operations/stages.md)) |
| The PV the controller binds | A Terraform-owned local PV, with `kubernetes.io/hostname` affinity — the placement anchor (D039) | `/work/KubeCoderDeploy/terraform/storage.tf` ([node-placement.md](node-placement.md)) |
| The Helm chart + values | `chart/`, with one values file per stage | `/work/KubeCoderDeploy/chart/values.yaml` (shared) and `config/{dev,prd}/values.yaml` ([stages.md](../operations/stages.md)) |
| Service load balancing | MetalLB assigns each env Service an IP held for the env's lifetime | HelmCharts' `configs/dev/metallb-system/` |
| HTTP front end + TLS termination | `nginxmanager`, which watches `nginx.webathome.org/*` Service annotations | HelmCharts' `charts/nginx/`; the keys the controller stamps on each offloaded port's front Service are `controllerConfig.exposure.frontServiceAnnotations`, whose default is this set; the controller's own front door is [controller-ingress.md](controller-ingress.md) |
| DNS for `<env-id>.home` | A dnsmasq controller watching the `dns.webathome.org/hostname` Service annotation | HelmCharts' `configs/prd/dnsmasq/`; the suffix is `controllerConfig.exposure.dnsSuffix` and the annotation key `controllerConfig.exposure.serviceAnnotations`, both defaulting to these homelab values (D191) |
| Secret delivery | External Secrets Operator against OpenBao — ClusterSecretStore `openbao-prd`, leaves under `eso/prd/kubecoder/<stage>/*` | chart `externalSecrets.secrets` ([secrets.md](../conventions/secrets.md)) |
| Image registry | `registry:5000` — the operator's own images only, not a mirror | [cluster-quirks.md](cluster-quirks.md) |
| SSH host-certificate CA | step-ca at `https://ca.home`, provisioner `kubecoder-jwk`, one for both stages; the chart mounts its root into the controller pod rather than the image baking it, and a configured `stepCa` refuses startup without it | `config/{dev,prd}/values.yaml`'s `controllerConfig.sshd.stepCa`; chart `controller-ca-configmap.yaml` renders `files/ca/homelab-root.crt` (a copy of the homelab root certificate) and `controller-deployment.yaml` hands the mounted path over as `KUBECODER_STEP_CA_ROOT` |
| Pod-log deep links | Headlamp | `config/{dev,prd}/values.yaml`'s `controllerConfig.headlampLogsUrl` |
| Build and deploy | Jenkins builds and promotes; Argo CD syncs each stage from its KubeCoderDeploy branch | [pipeline-dependencies.md](../operations/pipeline-dependencies.md); the operator runbook `/work/Ansible/docs/runbooks/argocd.md` |
| Dev image, toolchain images, samba, the `terraform-backend-git` service | `/work/DockerImages` — `kube-coder-dev`, `kube-coder-dev-local-home`, the `kube-coder-*-toolchain` set, `samba`, `terraform-backend-git` | chart `controllerConfig.images` / `toolchains` / `samba` / `services`; what KubeCoder may say about their contents is [toolchain-scope.md](../conventions/toolchain-scope.md) (D217) |
| Operator agent content | `/work/KubeCoderConfig`, installed into the shared `~/.claude` tier | [operator-skills.md](operator-skills.md) (D162) |

## Where the product still hard-codes this implementation

Everything above is configuration except these. Each is a place a second deployment would have to
patch code or a chart template rather than set a value — the concrete list a push-out has to clear:

| What | Where |
| --- | --- |
| The homelab annotation literals on the controller's **own** front door — the env Services take theirs from config | chart `controller-service.yaml`'s `metadata.annotations` and `mcp-public-service.yaml`'s `metadata.annotations` |
| `type: LoadBalancer` with `externalTrafficPolicy: Local`, with no Service-type key | `podcomposer.py`'s `PodComposer._service` |
| The registry host as a template literal rather than a value | chart `controller-deployment.yaml`'s `containers[].image`, `bot-deployment.yaml`'s `containers[].image`, `mcp-deployment.yaml`'s `containers[].image` |
| The exact-match toleration key in the chart template (D215) | chart `controller-deployment.yaml`'s `tolerations` entry |
| The homelab root certificate, shipped and mounted unconditionally (the SSH host-certificate CA row above) — a step-ca rooted anywhere else means swapping the chart's own certificate file or editing the templates, not setting a value; running no host CA at all *is* a value, `controllerConfig.sshd.stepCa` left out | chart `files/ca/homelab-root.crt`, `controller-ca-configmap.yaml`, `controller-deployment.yaml`'s `KUBECODER_STEP_CA_ROOT` env entry, the `ca` volume mount and the `ca` volume's `configMap` reference |

The default git author `kubecoder@homelab.local` (`worker/internal/setup/github.go`'s `defaultGitUserEmail`) is a homelab
literal too, but it already reads `GIT_USER_EMAIL` first (`github.go`'s `WireGithubAuth`), so it is the shape the
rows above are missing rather than another entry on the list.

The manual's published address is that shape too: the built site does carry the homelab origin in its
absolute URLs, but as a **sentinel** rather than an address — the manual container rewrites it at
container start from `controllerConfig.externalBaseUrl`, so each instance serves its own
([operator-manual.md](../conventions/operator-manual.md)).
