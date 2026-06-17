# KubeCoder — implementation handover

Starter context for building KubeCoder. The **node (Ansible) slice is done**; this
doc hands off to the next phase: the controller, worker, bot, and Helm chart.

## What KubeCoder is (30 seconds)

A controller that spins up **per-project dev environments** in Kubernetes — repos
cloned into `/work`, credentials as env vars, optional dev data sidecars — then
leaves them idle with a live tmux session running Claude until the operator
**connects in** (VS Code tunnel → tmux). Everything about an env comes from the
repo's `.kubecoder/config.yaml`; the only input to "create" is a GitHub reference.
Work is always operator-initiated.

**Three apps:** `bot` (Telegram menu) → `controller` (headless HTTP control plane,
the brain) → `worker` (in-pod agent). Env state lives in **k8s objects labelled
`env-id`, no database**.

**The specs are the source of truth — read them before designing/coding:**
- `/work/KubeCoderSpecs/README.md` — overview + the MVP cut.
- `/work/KubeCoderSpecs/slices/{controller,worker,bot,helm-chart}.md` — requirements
  + acceptance per slice (NOT build plans — turning these into design + code is the
  job).
- `/work/KubeCoderSpecs/api/{README,controller-api,controller-events,worker-api}.md`
  — the three API contracts.
- `/work/KubeCoderSpecs/decisions.md` — append-only decision log; read before
  overruling anything.

## Repos & layout

| Repo | Role |
|---|---|
| `/work/KubeCoder` | **The app code** (this repo) — controller + worker + bot. Currently just scaffolding (`.llmbox`, code-workspace). Built with **uv**, mirroring the `/work/DockerImages` layout (decision D037). |
| `/work/HelmCharts` | The `kubecoder` chart (two Deployments + RBAC + the storage). Deploys via `poetry run deploy <cluster>/<chart>` — read `/work/HelmCharts/CLAUDE.md`. |
| `/work/DockerImages` | Container images, incl. the `kube-coder-dev` image (FROM `llmbox-playwright`, app mapped in — D036). |
| `/work/Ansible` | Node provisioning — **done** (see below). Read `/work/Ansible/CLAUDE.md`. |
| `/work/KubeCoderSpecs` | Requirements / API / decisions (source of truth). |
| `/work/AnsibleSpecs` | Homelab doctrine + the `unattended-dev-controller` tracking slice. |

## How work happens here (important)

- **The operator runs all `terraform`, `ansible-playbook`, and `poetry run deploy`
  commands** against the real homelab. You prepare the change, propose the exact
  command, and wait. Hand back full output.
- You **may** use the SSH key at `/work/Obsidian/Attachments/id_ed25519_ansible`
  for **read-only** investigation (`ssh ansible@<host>.home sudo microk8s kubectl
  get …`). Anything that mutates is the operator's keystroke. (`id_ed25519_pve` is
  there too for `qm config` etc.)
- **Commit straight to `main`, small and often** — no topic branches (same in every
  repo). This sandbox can't push to GitHub (no creds); the operator pushes, which
  triggers the `iac-on-push` (Ansible) / `Jenkinsfile` (HelmCharts) target-state
  pipelines.
- Secrets are **ESO-backed** (External Secrets Operator → OpenBao); never hand-roll
  Secrets (D031). No database — env state is k8s objects labelled `env-id` (D024).

## DONE — the node (`srvk8s4`)

A dedicated high-performance microk8s **worker** on `pve.home`, built and verified:

- **VM** (`Ansible/terraform/prd/vms.tf`): VMID 916, `workload_class: interactive`
  (P-cores), **24 GB / 8 GB balloon min** (new `memory_floating_mb` attr on the
  `managed-vm` module), disks 20/80/100 GB (`scsi2` → zpool5). **DHCP** primary NIC
  (auto-registers `srvk8s4.home`); vlan-2 + vmbr1 static.
- **zpool5**: ZFS pool at `/zpool5` (ashift=12), via `zfs_pools` in
  `Ansible/.../host_vars/srvk8s4.yml`.
- **Joined worker-only**, outside the dqlite quorum (new `microk8s_worker_only` role
  capability: `microk8s join --worker`, kubectl-based idempotency, excluded from
  primary election, apiserver-only tasks gated off).
- **Labels:** `homelab.local/performance: high` (moved off srvk8s1) and
  `homelab.local/storage: zpool5` (so iac-provisioner schedules there).

### ⚠️ The taint contract — this shapes the chart/controller work

**srvk8s4 is taint-dedicated:** `homelab.local/performance=high:NoSchedule`
(decision **D044**, which reversed D039's original "no taint"). Only pods that
**tolerate** it schedule there; everything else stays on srvk8s1.

So **every KubeCoder pod (controller + env pods) must carry**:
```yaml
spec:
  # placement comes from the static-zfs-pv share's node-affinity (D034/D039) —
  # that PV pins to srvk8s4 + zpool5 and is the single source of truth for where
  # the controller and env pods land. Plus the toleration to be ALLOWED onto it:
  tolerations:
    - key: homelab.local/performance
      operator: Equal
      value: high
      effect: NoSchedule
```
The infra DaemonSets srvk8s4 needs already tolerate it: ceph-csi-cephfs/rbd (we
added `operator: Exists`), iac-provisioner / node-exporter / filebeat / calico
(already tolerate-all). The **MetalLB speaker** is the prd microk8s *addon* (not a
chart) and is the one exception — left for the `metallb-chart-migration` slice; env
LoadBalancers still work (announced from control-plane speakers).

The `bot` Deployment is unpinned — it has no placement constraint and runs anywhere
(D039). Don't give it the affinity/toleration.

### Commits that landed (all on `main`, may not be pushed yet)
- **Ansible**: worker-only-join + `k8s_node_taints` role capabilities; srvk8s4 VM +
  inventory; DHCP; taint; storage label.
- **HelmCharts**: ceph-csi-cephfs/rbd nodeplugin tolerations.
- **KubeCoderSpecs**: D044 + `ansible-node.md` compressed to as-built.
- **AnsibleSpecs**: node landing recorded in the slice + index.

### Node loose ends (low priority, operator-owned)
- srvk8s1 18→10 GB is written but takes effect on its next drained reboot.
- Acceptance #6 (the chart's `static-zfs-pv` actually binding to srvk8s4+zpool5 and
  the controller `mkdir`-ing an env folder) **closes with the chart** — the node-side
  prerequisite (iac-provisioner on srvk8s4) is confirmed in place. #7 (env LB + DNS)
  is confirmed working.

## NEXT — the four remaining slices

Per the MVP cut (`KubeCoderSpecs/README.md`): controller + bot services + the in-pod
worker agent, a `claude-dev` profile (`claude-code` + `code-tunnel`), the
Postgres/OpenSearch/MinIO service presets, a secret catalog, a namespace whitelist
(`pvginkel`, `netide`, `rustjs`), and **one real project end to end: DesignAssistant
with a Postgres sidecar**.

| Slice | Scope |
|---|---|
| **controller** | The brain. All k8s orchestration; composes env pods from k8s-YAML main + service containers; projects ESO secrets as env vars; admission gate (memory limits); history archival (the only component mounting both ZFS + the CephFS sink — D034); env lifecycle. Spec: `slices/controller.md`, `api/controller-api.md` + `controller-events.md`. |
| **worker** | Small in-pod agent (mapped into a `kube-coder-dev` pod): clone repos, set up + **resume** Claude (via a `SessionStart` hook — D041), run the **code-tunnel** (one shared identity across envs — D042). Spec: `slices/worker.md`, `api/worker-api.md`. |
| **bot** | BotFather-style Telegram menu; parameterless click-driven commands (D040). Pure adapter, reconciles from the controller. Spec: `slices/bot.md`. |
| **helm-chart** | `charts/kubecoder`: the two Deployments, RBAC, the **`static-zfs-pv`** share (placement anchor — closes #6), the **`static-cephfs-pv`** history sink, YAML container config + ESO wiring. Spec: `slices/helm-chart.md`. |

### Suggested first move for the new conversation
Don't dive straight into one app — the four interlock (the chart deploys the
controller; the bot reconciles from it; the worker is driven by it). **Start with a
build-plan/sequencing pass**: read the four slices + the three API contracts, settle
the dependency order and the thinnest end-to-end vertical (create one DesignAssistant
env → connect → Claude runs), then do the technical design for whichever slice goes
first. My leaning: the **controller** is the integration point everything needs, and
the **helm-chart**'s storage foundation is the natural companion (it gives a deploy
target and concretely closes node-acceptance #6). But confirm the order in the plan
rather than assuming.

### Decisions most relevant to the build (skim these in decisions.md)
D024 (no DB; bot reconciles), D027 (env-id slug = namespace-project), D031 (ESO
secret catalog), D034 (controller-side history archival), D036 (`kube-coder-dev`
image + map-in), D038 (`.kubecoder/config.yaml`), D041 (Claude resume via SessionStart
hook), D042 (one shared tunnel identity), D043 (the API boundary is the point),
**D044 (srvk8s4 taint — the toleration contract above)**.
