# The two stages — `kubecoder@dev` and `kubecoder@prd`

One chart, one branch, one node, two live instances. What actually differs between them, and what
they share. How a change reaches either is [deploy-operations.md](deploy-operations.md).

The release name and namespace are derived, not authored: `deploy_cli.release.resolve` builds both
as `<chart-dir>-<stage>`, so adding a stage directory under `configs/prd/kubecoder/` is all it takes
to mint one.

## What differs

| | `kubecoder@dev` | `kubecoder@prd` |
| --- | --- | --- |
| Namespace | `kubecoder-dev` | `kubecoder-prd` |
| ZFS dataset | `zpool5/kubecoder-dev`, 20G quota | `zpool5/kubecoder`, 80G quota |
| Host path behind the controller's `/zfs` | `/zpool5/kubecoder-dev` | `/zpool5/kubecoder` |
| Base URL | `https://kubecoder-dev.home` | `https://kubecoder.home` |
| Control-plane image tags | `:dev-latest` | `:prd-latest` |
| Worker ImageVolume tag | `kubecoder-worker:dev-latest` | `kubecoder-worker:prd-latest` |
| Vsix ImageVolume tag | `kubecoder-vsix:dev-latest` | `kubecoder-vsix:prd-latest` |
| Desktop VSIX + version manifest | `https://kubecoder-dev.home/desktop/` | `https://kubecoder.home/desktop/` |
| `maxEnvironments` on srvk8s4 | 2 | 5 |
| OpenBao ESO leaves | `eso/prd/kubecoder/dev/*` | `eso/prd/kubecoder/prd/*` |
| Telegram bot identity | the `dev/bot-token` leaf | the `prd/bot-token` leaf |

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

`configs/prd/kubecoder/_shared/infrastructure.tf` derives every durable name from `var.stage`:

```hcl
dataset = var.stage == "prd" ? "kubecoder" : "kubecoder-${var.stage}"
quota   = var.stage == "prd" ? "80G" : "20G"
size    = var.stage == "prd" ? "80Gi" : "20Gi"
```

**prd keeps the bare `kubecoder` name** rather than becoming `kubecoder-prd`, because the
`static-zfs-pv` module sets `prevent_destroy = true` on the dataset and renaming a live one would
trip that guard. Every other stage gets `kubecoder-<stage>` at a 20G quota with no further change.

The dataset's node path and the controller's view of it are two separate declarations that **must
stay in sync**: the Terraform dataset name above, and `controllerConfig.storage.zfsHostPath` in the
stage's values file (the chart default `/zpool5/kubecoder` is prd's). The PV that exposes the
dataset is what pins the controller to srvk8s4 — placement comes from the storage anchor, never a
hand-written `nodeSelector` ([node-placement.md](../platform/node-placement.md)).

## What the two stages share

- **The node.** Both run on srvk8s4 against the one `zpool5`; the per-stage `maxEnvironments` caps
  are what split its capacity between them (D066). Each stage's entry is required, not advisory: a
  stage whose overlay left the node uncapped would refuse every create and start
  ([admission.md](../../controller/docs/lifecycle/admission.md)).
- **Every image the DockerImages pipeline builds** — the dev/env image
  `registry:5000/kube-coder-dev:latest`, the toolchain images, the local-home ImageVolume, the
  samba image, and the controller pod's `kube-coder-tunnel-reclaim` sidecar. None of them is
  stage-split: both stages name the same floating tag, and the DockerImages job builds `:latest`
  (or a matrix tag) and then triggers the same target-state deploy. **A DockerImages build reaches
  dev and prd at once, with no promotion gate** — the dev→prd staging split covers only the chart's
  seven of the eight images `KubeCoder/Build-Main` produces
  ([deploy-operations.md](deploy-operations.md)).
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

`externalSecrets.secrets` is a map with an empty chart default, and helm merges exactly **one**
stage overlay — it does not union the two. Every ESO leaf a stage needs must therefore be declared
in that stage's own values file; an absent leaf silently renders no ExternalSecret and no Secret,
and the pods that reference it never start. The same applies to any `controllerConfig` key a stage
needs to differ on: declare it in both overlays, or in the chart default they share
([deploy-hazards.md](deploy-hazards.md)).
