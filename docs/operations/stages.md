# The two stages — `kubecoder@dev` and `kubecoder@prd`

One chart, one node, two live instances. What actually differs between them, and what they share.
How a change reaches either is [deploy-operations.md](deploy-operations.md).

Each stage is an Argo CD Application, `kubecoder-<stage>`, deploying into the namespace of the same
name from KubeCoderDeploy's chart with that repo's `config/<stage>/` files. A stage is minted by its
own `config/<stage>/` directory there plus an entry in Argo's application registry
(`/work/Ansible/docs/runbooks/argocd.md`, "Registering, undeploying and unregistering an app").

## What differs

| | `kubecoder@dev` | `kubecoder@prd` |
| --- | --- | --- |
| Namespace | `kubecoder-dev` | `kubecoder-prd` |
| ZFS dataset | `zpool5/kubecoder-dev`, 20G quota | `zpool5/kubecoder`, 80G quota |
| Host path behind the controller's `/zfs` | `/zpool5/kubecoder-dev` | `/zpool5/kubecoder` |
| Base URL | `https://kubecoder-dev.home` | `https://kubecoder.home` |
| KubeCoderDeploy branch Argo syncs | `main` | `prd` |
| Control-plane image tags | `:dev-<n>`, Build-Main's pin | `:prd-<n>`, the promoted retag |
| Worker ImageVolume tag | `kubecoder-worker:dev-<n>` | `kubecoder-worker:prd-<n>` |
| Vsix ImageVolume tag | `kubecoder-vsix:dev-<n>` | `kubecoder-vsix:prd-<n>` |
| Desktop VSIX + version manifest | `https://kubecoder-dev.home/desktop/` | `https://kubecoder.home/desktop/` |
| `maxEnvironments` on srvk8s4 | 2 | 8, the chart default |
| `timers.overflowSlots` / `timers.queueMinutes` | 2 / 30 | 2 / 30 |
| OpenBao ESO leaves | `eso/prd/kubecoder/dev/*` | `eso/prd/kubecoder/prd/*` |
| Telegram bot identity | the `dev/bot-token` leaf | the `prd/bot-token` leaf |
| Telegram alerts chats (`bot.alertChatIds`) | the operator's DM, also its app chat | the homelab alerts group |

Namespace-local Secret *names* are identical in both (`kubecoder-bot-token`,
`kubecoder-client-token-bot`, …) — isolation comes from the namespace, not from naming. The base URL appears twice per stage and
the two must agree: `service.controller.serverName` (which drives nginx routing and DNS
registration off the Service annotation) and `controllerConfig.externalBaseUrl` (which the
controller mints the tunnel, SSH and logs links under). prd's `serverName` carries both
`kubecoder.home` and the short `kubecoder`.

The desktop VS Code extension picks its stage twice too, and neither choice is derived from the
other: `kubecoderDesktop.controllerUrl` says which fleet a window drives, and
`kubecoderDesktop.updateManifestUrl` says which stage's build it self-updates to. Both default to
prd, so pointing a window at dev means moving both
([vscode-desktop/docs/packaging.md](../../vscode-desktop/docs/packaging.md)). The manual its help
button opens needs no third setting: it is composed off `controllerUrl`, so it follows the fleet the
window drives ([row-actions.md](../../vscode-desktop/docs/row-actions.md)).

## The stage-derived ZFS dataset (D180)

Each stage's `config/<stage>/terraform.tfvars` in KubeCoderDeploy names its dataset, quota and PV
size, and `terraform/storage.tf` creates them:

```hcl
# config/dev/terraform.tfvars          # config/prd/terraform.tfvars
zfs_dataset = "kubecoder-dev"          zfs_dataset = "kubecoder"
zfs_quota   = "20G"                    zfs_quota   = "80G"
zfs_size    = "20Gi"                   zfs_size    = "80Gi"
```

**prd keeps the bare `kubecoder` name** rather than becoming `kubecoder-prd`, because
`terraform/storage.tf` sets `prevent_destroy = true` on the dataset and renaming a live one would
trip that guard. Every other stage gets `kubecoder-<stage>`.

The dataset's node path and the controller's view of it are two separate declarations that **must
stay in sync**: the Terraform dataset name above, and `controllerConfig.storage.zfsHostPath` in the
stage's values file (the chart default `/zpool5/kubecoder` is prd's). The PV that exposes the
dataset is what pins the controller to srvk8s4 — placement comes from the storage anchor, never a
hand-written `nodeSelector` ([node-placement.md](../platform/node-placement.md)).

## What the two stages share

- **The node.** Both run on srvk8s4 against the one `zpool5`; the per-stage `maxEnvironments` caps
  are what split its capacity between them (D066), each stage's scheduled timer runs free to go
  `timers.overflowSlots` past its own cap (D283). Each stage's entry is required, not advisory: a
  stage whose values left the node uncapped would refuse every create and start
  ([admission.md](../../controller/docs/lifecycle/admission.md)).
- **The environment facility's images** — the dev image, the toolchains, the local-home
  ImageVolume and samba among them — and the controller pod's `kube-coder-tunnel-reclaim` sidecar.
  None of them is stage-split: KubeCoderDeploy's shared `chart/values.yaml` names each once, on a
  floating tag, and the controller composes a facility image on `registry:5000` by the digest it
  resolves at environment start (D274). **A DockerImages build reaches dev and prd at their next
  environment start, with no promotion gate**, and tunnel-reclaim at each controller's next restart.
  The dev→prd staging covers the app: the seven images `KubeCoder/Build-Main` pins, the chart and
  the stage config ([deploy-operations.md](deploy-operations.md)).
- **The samba credential**, `shared/samba/users#pvginkel` — stage-independent, with no dev twin.
- **The step-ca provisioner.** One JWK provisioner, `kubecoder-jwk`, serves both stages, so its
  password is one secret behind two stage-pathed leaves
  (`eso/prd/kubecoder/<stage>/step-ca-provisioner-password`) rather than two credentials. The value
  reaches the controller container as an environment variable, so it is read at pod start and a
  rotation lands only once both stages' controllers have rolled. Its root certificate is shared the
  same way and is no leaf at all — the chart ships one file and mounts it into both stages'
  controller pods — and a configured `stepCa` refuses startup without either half. The provisioner
  itself lives in the `ca.json` of the separate step-ca release, which KubeCoder's chart does not
  deploy ([secrets.md](../conventions/secrets.md)).

## Adding a leaf to a stage

`externalSecrets.secrets` is a map with an empty chart default, and the render merges exactly
**one** stage file — it does not union the two. Every ESO leaf a stage needs must therefore be declared
in that stage's own values file; an absent leaf silently renders no ExternalSecret and no Secret,
and the pods that reference it never start. The same applies to any `controllerConfig` key a stage
needs to differ on: declare it in both stage files, or in the chart default they share
([deploy-hazards.md](deploy-hazards.md)).
