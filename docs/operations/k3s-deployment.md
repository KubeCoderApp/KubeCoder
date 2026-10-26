# Deploying KubeCoder on a single-node k3s VM

This doc is the **target deployment shape**: how one fresh VM becomes a KubeCoder deployment once the
dependency gaps are closed. Pieces that do not exist yet are marked inline as `> **Gap n** — …`, each
pointing at that gap's entry in `../KubeCoderSpecs/handovers/k3s-deployment-gaps.md`.
The operator ruled that this file **may describe unbuilt pieces** — a deliberate exception
to the documentation model's "ground every claim" rule, confined to this file. **When a gap closes,
delete its note here.** What the product requires of a cluster is
[dependencies.md](../platform/dependencies.md); the filesystem guarantees behind step 3 are
[storage-requirements.md](../platform/storage-requirements.md); the operator's homelab as *one*
implementation of these slots is [homelab-implementation.md](../platform/homelab-implementation.md).

## 1. The VM

Ubuntu 24.04 LTS running **rootful** k3s. 24.04 restricts unprivileged user namespaces through
AppArmor (`kernel.apparmor_restrict_unprivileged_userns=1`): rootful k3s itself is unaffected, but a
container process that creates one is not — a sandboxed headless session's does, which is what the
AppArmor profile of step 9 is for. Size it from the homelab node: **8 vCPU, 20 GiB RAM**, plus a
**separate disk** for env storage, which grows with every environment's `work/` tree, home overlays and
sidecar data. Give the VM the hostname the cluster should know the node by — it becomes a key in
`controllerConfig.nodes` (step 7).

## 2. k3s

```bash
curl -sfL https://get.k3s.io | INSTALL_K3S_VERSION=v1.36.4+k3s1 sh -
```

Kubernetes **1.36** is the version to want: `ImageVolume` is GA and locked on, and KubeCoder needs it
unconditionally — every env pod mounts three (worker binaries, the packaged extension, the `~/.local`
overlay). Its containerd is 2.3.4, past the ≥2.1 image volumes require. On k3s ≤ 1.34 the feature is
beta and off, so enable the gate on both the API server and the kubelet:
`--kube-apiserver-arg=feature-gates=ImageVolume=true --kubelet-arg=feature-gates=ImageVolume=true`.
What k3s bundles, and what KubeCoder does with it:

- **Traefik** — IngressClass `traefik`, the default class; the ingress controller step 6 targets.
- **CoreDNS** — required; controller and env pods resolve Services by name.
- **metrics-server** — optional; node metrics reads degrade to unknown without it (`k8s.py`'s `K8sClient.read_node_memory_usage`, `list_pod_memory_usage`).
- **ServiceLB** — usable, not assumed: it publishes a LoadBalancer Service through a hostPort, so **two
  LB Services on the same port cannot coexist on one node** — exactly the shape a per-env LoadBalancer
  takes, and why the default here is Ingress + NodePort. `--disable=servicelb` is fine.
- **local-path-provisioner** — *not* KubeCoder's route: it places volumes at provisioner-chosen paths,
  and the env share must be a **known host path** both controller and env pods address (step 3).

Smoke-test image volumes first — k3s#14323 reports them mounting empty on a 1.36 build. A throwaway pod
with a `volumes[].image` source and an `ls` of the mount is enough; empty means no env will ever start.

## 3. Storage

One directory on the data disk — say `/srv/kubecoder` — owned `1000:1000` (the controller's `homeUid`,
`config.py`'s `StorageConfig.home_uid`). Everything KubeCoder persists lives under it: per-env `work/` and `state/`, home
overlays, sidecar data, and the shared home at `<share>/system/home`. The requirement is a set of
guarantees, not a filesystem product — [storage-requirements.md](../platform/storage-requirements.md)
states them; ZFS, ext4 and xfs on a local disk all qualify. The chart creates a local PersistentVolume
and PVC from that host path for the controller, or binds an existing claim you name; env pods use no
PVC at all, hostPath-mounting subtrees of the same directory (`podcomposer.py`'s `_host_path`), which is what
makes controller and env pods see one coherent filesystem.

> **Gap 1** — no chart in this repo yet; today's lives in the operator's KubeCoderDeploy repo and
> hard-binds a pre-provisioned ZFS PV. **Gap 6** — the configurable local-PV-from-host-path route, and the
> PVC+subPath alternative's hazards, are unsettled.

## 4. Registry

Any registry the node can pull from and CI can push to: in-cluster `registry:2`, one on the VM, or an
external one. For plain HTTP, declare it in `/etc/rancher/k3s/registries.yaml` with an `http://`
endpoint and restart k3s — k3s's embedded distributed mirror is **read-only** and no substitute. Push
the eight component images the chart needs — controller, worker, vsix, bot, mcp, manual, ingress,
tunnel-reclaim, all built by this repo's `Jenkinsfile` — plus your own **dev container**,
**toolchain** and **localHome** images; what KubeCoder requires *of* those images — never what they contain (D217) —
is [image-requirements.md](../platform/image-requirements.md). Name the registry in
`controllerConfig.digestRegistries` — `plainHttp: true` for a plain-HTTP one — and every environment
start runs those last three by their current digest, so a node that already holds a build does not
pull it again. The controller pod asks the registry for each digest itself, so it must reach the
registry too; left unset, every image runs as written
([pod-composition.md](../../controller/docs/kubernetes/pod-composition.md#facility-images-are-composed-by-digest-and-no-pull-policy-is-forced-d274)).

Building the eight needs egress beyond your own registry: their bases are upstream references on
`docker.io`, plus `ghcr.io` for the pinned `uv`, and the builds fetch dependencies from Debian's
repositories, PyPI and the Go module proxy — the controller's from smallstep's package repository as
well, and tunnel-reclaim's `code` CLI from `update.code.visualstudio.com`
([pipeline-dependencies.md](pipeline-dependencies.md)). The manual image needs no build argument
for your host: it bakes a sentinel origin and stamps your `controllerConfig.externalBaseUrl` over it
at container start ([operator-manual.md](../conventions/operator-manual.md)).

> **Gap 9** — the dev container's advisory path shells `sudo /usr/bin/apt-get`, so the image
> requirement is apt specifically rather than a configurable run-command.

## 5. Secrets

Plain Kubernetes Secrets in the release namespace. Nothing in the product reaches for a secret manager:
it consumes ordinary `secretKeyRef`s and Secret volumes **by name**, so author them from chart values
or create them however you like (`kubectl`, sealed-secrets, sops). ESO is one alternative, not the
default.

| Secret material | Consumed as |
| --- | --- |
| Telegram bot token | `KUBECODER_BOT_TOKEN` (bot) |
| Client token, bot | `KUBECODER_CLIENT_TOKEN_BOT` (controller) + `KUBECODER_CLIENT_TOKEN` (bot) |
| Client token, mcp | `KUBECODER_CLIENT_TOKEN_MCP` (controller) + `KUBECODER_CLIENT_TOKEN` (mcp) |
| MCP bearer token | `KUBECODER_MCP_AUTH_TOKEN` (mcp); the same Secret is referenced by name for `fleetAdmin` environments (step 9) |
| GitHub PAT | `KUBECODER_GITHUB_TOKEN` (controller) |
| step-ca provisioner password | `KUBECODER_STEP_CA_PROVISIONER_PASSWORD` — only with `sshd.stepCa`, which also needs the CA root as a mounted file (step 9) |
| The **catalog** Secret | named by `KUBECODER_CATALOG_SECRET`, default `kubecoder-secret-catalog` |

The catalog is validated at bring-up: a missing required key fails the environment, not just a feature.
What it must hold unconditionally is one key per `controllerConfig.kubeconfigs` entry (step 7) and
every key the `controllerConfig.secrets` map names — none at all if you declare neither. Add the
samba credential key when samba is on, one key per
`controllerConfig.services` entry that declares `secrets:`, and `github-rw` for environments whose
manifest asks for `github: rw`.

> **Gap 1** — inline / existing-Secret authoring is a chart feature that does not exist.

## 6. Ingress and DNS

The controller sits behind a standard `Ingress` on class `traefik` at the host in
`controllerConfig.externalBaseUrl`. Environments need two exposures: **HTTP ports** as Ingress hosts
`<port>.<env-id>.<suffix>` — the suffix is `controllerConfig.exposure.dnsSuffix`, `home` unless you
set it — and **ssh / samba** as NodePorts (or a LoadBalancer where one exists, subject to step 2's
ServiceLB caveat).

> **Gap 4** — env Services are hard-coded `type: LoadBalancer` (`podcomposer.py`'s `PodComposer._service`), and each
> offloaded HTTP port gets a ClusterIP front Service of its own (`podcomposer.py`'s `PodComposer._front_services`);
> Ingress-based exposure does not exist.

DNS for the wildcard `*.<suffix>` is **undecided**:

- **A wildcard A record in DNS you control** → the node IP: cleanest, works offline.
- **`nip.io` / `sslip.io`**: zero setup, internet-dependent, shares Let's Encrypt rate limits.
- **dnsmasq on the node**, `address=/<suffix>/<node-ip>`: trivial, but clients must use that resolver.
- **A DNS controller watching Service annotations**: what the homelab runs, and why the composer stamps
  an annotation at all. The keys it stamps on the env Service are
  `controllerConfig.exposure.serviceAnnotations`, so another provider's vocabulary is a value to set
  rather than a change to make.

> **Gap 5** — a decision to make, not a feature to build.

## 7. Install the chart

```bash
helm upgrade --install kubecoder <chart> -n kubecoder --create-namespace -f values.yaml
```

```yaml
storage: { hostPath: /srv/kubecoder }              # Gap 1 — replaces the ZFS PV binding
images: { controller: myreg/kubecoder-controller:latest }  # …and bot, mcp, ingress, manual, tunnelReclaim
controllerConfig:
  externalBaseUrl: https://kubecoder.example
  internalBaseUrl: http://kubecoder-controller:8080
  defaultProfile: claude-dev
  images:                                          # the three ImageVolumes every env pod mounts
    worker: myreg/kubecoder-worker:latest
    vsix: myreg/kubecoder-vsix:latest
    localHome: myreg/kube-coder-dev-local-home:latest
  placement: {}                                    # one untainted node: no affinity, no tolerations
  exposure:                                        # every key defaults to the homelab's own value
    dnsSuffix: envs.example
    serviceAnnotations: {}                         # what your DNS provider reads off the env Service
    frontServiceAnnotations: {}                    # …and your TLS edge off each offloaded port's
  nodes: { my-k3s-node: { maxEnvironments: 5 } }
  whitelist: [{ namespace: <github-owner>, kind: user }]
  kubeconfigs:                                     # each env's ~/.kube; absent ⇒ nothing is projected
    - file: config
      catalogKey: kubeconfig
      description: read-only on the cluster.       # verbatim into the env's CLAUDE.md
    - file: config-write
      catalogKey: kubeconfig-write
      description: an **elevated** read-write kubeconfig.
      grant: { name: kubeWrite, default: false }   # the `capabilities.<name>` an env sets
  github: { apiBaseUrl: https://api.github.com, cloneHost: github.com, token: <ref> }  # Gap 1 — token
bot: { enabled: true, allowedChatIds: ["123456789"], alertChatIds: ["123456789"] }  # Gap 1 — `enabled`
mcp: { enabled: true }                                           # Gap 1 — `enabled`
```

Every `controllerConfig` key above exists today and is rendered verbatim into the controller's config
file; `storage.hostPath`, `github.token`, `bot.enabled` and `mcp.enabled` do not.

The controller validates that whole block as it parses it, so a bad value refuses the controller's
start at deploy rather than surfacing on the first environment that would have hit it: an
`exposure.dnsSuffix` that is no DNS name, an annotation key the API server would reject or a value
template that does not render, a `kubeconfigs` entry whose `catalogKey` is no legal volume name or
whose `grant.name` an environment could never override. Each offence names the key and the value;
the full list is [config-model.md](../../controller/docs/config/config-model.md#startup-guards).

> **Gap 10** — an empty `placement` does not work today: `CapacityService.target_node()` resolves
> the node from the placement labels and raises when they match nothing (`capacity.py`'s `CapacityService.target_node`), so a
> single untainted node still needs a label pair and a matching `placement.nodeAffinity`.

## 8. Seed the shared home

`<share>/system/home` is operator-seeded; the controller only creates and re-owns the directory and the
overlay mountpoints
([shared-home-provisioning.md](../../controller/docs/state/shared-home-provisioning.md)). Put into it
the **Anthropic credential** — `~/.claude/.credentials.json`, from logging Claude Code in once and
copying the file in; there is no configuration for it, every env pod reads this one file, and the
controller reads its access token for the subscription's usage, never writing the file
([usage.md](../../controller/docs/surfaces/usage.md)) — a **git
identity** (`GIT_USER_NAME` / `GIT_USER_EMAIL` in the profile's `env:`, or a `.gitconfig`), and, if
`controllerConfig.codeTunnel.enabled`, the **VS Code tunnel device login**: a one-time device flow
whose token lands in `.vscode-cli-shared/` and is shared by every tunnel.

`~/.claude` carries Claude Code's **settings** beside that credential, and neither is a per-env
overlay — both are shared. A session in **any** environment therefore runs as that Claude account and
auto-fetches the **claude.ai connectors** enabled on it, so whatever you have connected there is a
tool in every agent's hands, KubeCoder's own MCP adapter included — aimed at whichever instance the
connector names rather than the one the agent is running in. `disableClaudeAiConnectors: true` in
this same `.claude/settings.json` turns that fetch off for the whole deployment at once; worth a
decision here rather than after the first environment, and it changes nothing on claude.ai itself.

## 9. Optional pieces

Each is a `controllerConfig` block; absent means the feature is absent.

- **`samba`** — SMB over each env's `/work`; presence is the whole switch
  ([samba-work-share.md](../platform/samba-work-share.md)).
- **`sshd.enabled`** — in-pod sshd; a non-empty `sshd.authorizedKeys` is mandatory with it
  ([ssh-transport.md](../platform/ssh-transport.md)). **`sshd.stepCa`** adds SSH host certificates
  from a smallstep CA; without it clients TOFU per env. Configuring it also requires the CA's root
  certificate mounted into the controller pod as a file and named by `KUBECODER_STEP_CA_ROOT` —
  startup refuses the block unless that variable names a file the controller can read.
- **`codeTunnel.enabled`** — VS Code dev tunnels through Microsoft's relay; off by default (D219).
- **`kaniko`** — the image-builder sidecar; a repo opts in too, with `imageBuilder: true`
  ([image-builder.md](../platform/image-builder.md)).
- **`headlampLogsUrl`** — a deep link to a log viewer; unset ⇒ no log link is rendered.
- **`sandboxAppArmorProfile`** — the name of a node-loaded AppArmor profile, stamped on the dev
  container and every tool/toolchain sidecar, that lets a headless session be created with a write
  scope; unset ⇒ nothing is stamped and every sandboxed headless create is refused. Load the profile
  on the nodes before setting it ([below](#the-sandbox-apparmor-profile)).

The `fleetAdmin` capability is the one optional feature that is **not** a `controllerConfig` block:
its deployment half is two environment variables on the controller Deployment,
`KUBECODER_MCP_URL` (the adapter's in-cluster endpoint, `http://kubecoder-mcp:8080/mcp` under this
chart) and `KUBECODER_MCP_AUTH_SECRET` (the name of the Secret holding the adapter's bearer under
key `token` — the same Secret the adapter itself reads). Set both and an environment may opt in with
`capabilities.fleetAdmin: true`; leave either unset or blank and every environment composes as
before, an environment that asked carrying a warning
([fleet-admin.md](../platform/fleet-admin.md)).

### The sandbox AppArmor profile

A headless session created with `sandbox`, `sandboxWritableDirs` or `sandboxReadOnlyCwd` runs its
`claude` — and each `cexec` it issues, in the tool sidecar — inside a user and mount namespace the
worker builds, every mount outside the session's write scope remounted read-only
([sandbox.md](../../worker/docs/sandbox.md), [worker-api.md](../api/worker-api.md)). A container can only do that under an AppArmor profile
that lets it mount inside a user namespace it owns, and neither stock choice does. 24.04's
`kernel.apparmor_restrict_unprivileged_userns=1` moves an `Unconfined` container process that
creates a user namespace into the kernel's restrictive `unprivileged_userns` profile, where it
cannot write its uid map; a confined process keeps its own profile across the creation, so that
profile's `mount` rule decides — and containerd's default profile says `deny mount,`. The profile
KubeCoder needs is containerd 2.1's default template with `deny mount,` replaced by `mount,` and
`pivot_root,`:

```
#include <tunables/global>

profile kubecoder-sandbox flags=(attach_disconnected,mediate_deleted) {
  #include <abstractions/base>

  network,
  capability,
  file,
  umount,
  mount,
  pivot_root,
  signal (receive) peer=unconfined,
  signal (receive) peer=runc,
  signal (receive) peer=crun,
  signal (send,receive) peer=kubecoder-sandbox,

  deny @{PROC}/* w,
  deny @{PROC}/{[^1-9],[^1-9][^0-9],[^1-9s][^0-9y][^0-9s],[^1-9][^0-9][^0-9][^0-9]*}/** w,
  deny @{PROC}/sys/[^k]** w,
  deny @{PROC}/sys/kernel/{?,??,[^s][^h][^m]**} w,
  deny @{PROC}/sysrq-trigger rwklx,
  deny @{PROC}/mem rwklx,
  deny @{PROC}/kmem rwklx,
  deny @{PROC}/kcore rwklx,

  deny /sys/[^f]*/** wklx,
  deny /sys/f[^s]*/** wklx,
  deny /sys/fs/[^c]*/** wklx,
  deny /sys/fs/c[^g]*/** wklx,
  deny /sys/fs/cg[^r]*/** wklx,
  deny /sys/firmware/** rwklx,
  deny /sys/devices/virtual/powercap/** rwklx,
  deny /sys/kernel/security/** rwklx,

  ptrace (trace,tracedby,read,readby) peer=kubecoder-sandbox,
}
```

Install it on each node as `/etc/apparmor.d/kubecoder-sandbox` and load it with
`apparmor_parser -r /etc/apparmor.d/kubecoder-sandbox`; `apparmor.service` reloads that directory at
boot, before k3s. It is a node-level kernel object — no namespace, no cluster resource — so a
privileged DaemonSet can load it where the node is not provisioned by hand. Then set
`controllerConfig.sandboxAppArmorProfile: kubecoder-sandbox`.

- **Every node an env pod can land on needs it once the key is set.** The composer stamps
  `securityContext.appArmorProfile: {type: Localhost, localhostProfile: kubecoder-sandbox}` on every
  env pod, and a container naming a profile its node has not loaded fails to create — so the
  environment does not start, whether or not any session asks for a box.
- **Env pods must be allowed to create user namespaces.** KubeCoder stamps no `seccompProfile`, so
  this holds unless the kubelet defaults pods to `RuntimeDefault` (`seccompDefault`, off unless
  configured): the runtime's default seccomp profile refuses the box's `unshare` to a container
  without `CAP_SYS_ADMIN`.
- **Unset, a sandboxed create is refused, never run unboxed.** With the key unset — or on a pod
  composed before it was set — the worker refuses every headless create carrying a sandbox field
  with `409 capability-unavailable`, naming `controllerConfig.sandboxAppArmorProfile`.
  `disableFleetAdmin` needs no profile.

What the profile loosens is narrow: a process under it may mount and `pivot_root` only inside a user
namespace it owns, because outside one `mount` still needs `CAP_SYS_ADMIN` — which a container
holds only where its authored `securityContext` adds it, and such a container can then mount outside
one too. Its `/proc` and `/sys` denies and its ptrace scope are containerd's defaults, unchanged.

## 10. First environment

Whitelist the GitHub owner (`controllerConfig.whitelist`), then create the environment through the
Telegram bot or, from inside an existing env, with `kc`. Check: the env pod reaches `Running` with all
its sidecars, its Service and Ingress exist, and `<share>/envs/<env-id>/` holds a `work/` tree with the
repo cloned into it. The repo must be on **GitHub** — enumeration goes through the GitHub API and the
PAT is embedded only for clones on `github.cloneHost`; a GitHub Enterprise deployment retargets both
([dependencies.md](../platform/dependencies.md)), but generic git hosting is not part of this target.

> **Gap 12** — the bot is the only enrollment-approval UI, so a deployment without Telegram has no
> approval path. **Gap 15** — generic (non-GitHub) repo hosting is explicitly below the line.

## 11. As a CI target

These same steps are the shape of an isolated CI run: clone a VM from a Proxmox template (`qm clone`,
`POST /nodes/{node}/qemu/{vmid}/clone` with cloud-init, or Terraform's `bpg/proxmox`), run steps 2–7
unattended, then run the suites and a live check. The six suites need **neither cluster nor network**
([pipeline-dependencies.md](pipeline-dependencies.md)) — what a VM buys is the live check that today
only `kubecoder@dev` can serve. GitHub Actions is the intended driver once the project goes public.

> **Gap 13** — none of this exists. **Gap 14** — until it does, live verification stays bound to the
> operator's dev deployment.
