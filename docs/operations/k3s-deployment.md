# The default install, on a single-node k3s

KubeCoder is installed with its own chart, `charts/kubecoder` in the public repository
[KubeCoderApp/HelmCharts](https://github.com/KubeCoderApp/HelmCharts). That repository holds the steps
from a clean Linux machine to the first environment
([install/README.md](https://github.com/KubeCoderApp/HelmCharts/blob/main/install/README.md)) and
explains every setting, in the chart's own `values.yaml`. This page has the design behind the two, and
the one step they don't have yet, [the sandbox profile](#the-sandbox-apparmor-profile). What KubeCoder
requires of any cluster is [dependencies.md](../platform/dependencies.md).

Pieces that don't exist yet are marked inline as `> **Gap n** — …`, each pointing at that gap's entry in
the spec repository's `handovers/k3s-deployment-gaps.md`. The operator ruled that this file **may
describe unbuilt pieces** — a deliberate exception to the documentation model's "ground every claim"
rule, confined to this file. **When a gap closes, delete its note here.**

## The install page is the text that is tested (D321)

`install/README.md` in HelmCharts is the page a person follows and the script a test runs.
`install/run.py` beside it reads the page, takes what an installer supplies from the environment, and
runs the page's blocks in their order, each in a bash of its own. The manifests and values that the
blocks use lie beside the page as files. So no step can be right on the page and wrong in the test, and
an installer sees each command that runs as root before they run it. What only a person can do, such as
signing in to Claude, is marked *(by hand)* on the page, and the program passes over it.

There is no second list of the steps, here or anywhere: a step that is wrong is corrected on that page.
Trying the page on a machine is part of the run loop's test phase
([slice-test-plan.md](slice-test-plan.md)).

> **Gap 13** — a test that installs k3s anew and follows the page by itself. Today a session starts each
> trial. **Gap 14** — until that test exists, live verification stays bound to a deployment of the
> operator's.

## With every setting left alone (D320)

Beside the Secrets, an installer supplies the values that can't have a default and no others: the
Telegram chats, the GitHub owners, the SSH keys, and the two images that only they can build, the dev
image and the one with Claude Code.
The chart refuses to render while one of these is missing, and names all that are. The rest is decided:

- **Always on,** with no switch in the chart: the Telegram bot and the MCP adapter, and SSH and the Samba
  share of every environment. The chart always sets the deployment's half of the
  [image builder](../platform/image-builder.md) and of [fleet reach](../platform/fleet-admin.md) too, so
  there a repository's own key is the whole switch.
- **Off until a value switches it on:** DNS, an HTTPS proxy, SSH host certificates, OIDC for the MCP
  adapter, and the sandbox profile. The chart's `values-full.yaml` is the example with all five on. SSH host
  certificates, and an annotation that names `{host}`, need the DNS suffix, and the chart refuses to
  render them without it, as the controller refuses to start. The VS Code tunnel
  is off as well and not in that file: its sidecar's image holds the VS Code CLI and isn't published, so
  whoever switches the tunnel on names an image of their own.
- **A load balancer that gives each Service an IP address of its own is required.** Every environment has
  SSH on port 22 and Samba on 445, so two of them can't share an address. The controller and the MCP
  adapter get an address each as well, over plain HTTP.
- **No node is named.** `placement` and `nodes` are empty, so environments run on the controller's own
  node ([node-placement.md](../platform/node-placement.md#without-labels-the-controllers-own-node-d318)),
  five at the same time, by `defaultMaxEnvironments`
  ([admission.md](../../controller/docs/lifecycle/admission.md#a-node-nobody-named-takes-the-default-cap-d319)).
- **The files are in a directory on that node**, or behind a claim the installer names
  ([storage-requirements.md](../platform/storage-requirements.md#how-it-is-mounted-today)).
- **Secrets are named and not made** ([secrets.md](../conventions/secrets.md)).
- **No services and no toolchains**, with an example of each in the comments. The chart so has no versions
  of other people's software to keep up with.

**Nobody has to name an address.** `externalBaseUrl` and `exposure.dnsSuffix` are empty, and an installer
without DNS leaves them so. Every link then starts with an address that the load balancer gave out:
KubeCoder's links to itself with that of its own Service
([own-address.md](../../controller/docs/architecture/own-address.md)), and an environment's with that of
the environment ([env-exposure.md](../../controller/docs/kubernetes/env-exposure.md)).

**A port that asks for HTTPS has it without a proxy.** KubeCoder is its own CA there: the env's worker ends
the HTTPS, and the installer puts KubeCoder's root on each machine that opens such a port
([certificate-authority.md](../../controller/docs/state/certificate-authority.md)). Without DNS that takes
addresses in a private range. KubeCoder itself and the MCP adapter stay on plain HTTP.

> **Gap 5** — the default has no DNS for environments; full gets it from `k8s_gateway`, which isn't built.

> **Gap 9** — the dev container's advisory path shells `sudo /usr/bin/apt-get`, so the requirement on the
> dev image is apt specifically rather than a configurable run-command. **Gap 15** — generic (non-GitHub)
> repository hosting is explicitly below the line.

## What k3s brings, and what KubeCoder does with it

Kubernetes **1.36** is the version to want: image volumes are GA and locked on there, and every env pod
mounts three. k3s#14323 reports them mounting empty on a 1.36 build, and then no environment starts,
which is why the install tries one before it installs KubeCoder.

- **ServiceLB** — left out. It publishes a LoadBalancer Service through a host port, so two Services on one
  port cannot coexist on a node.
- **Traefik** — left out. Nothing in the default install is an `Ingress`.
- **CoreDNS** — required; controller and env pods resolve Services by name.
- **metrics-server** — optional; node metrics reads degrade to unknown without it (`k8s.py`'s
  `K8sClient.read_node_memory_usage`, `list_pod_memory_usage`).
- **local-path-provisioner** — not used: it places volumes at paths of its own choice, and the env share
  must be a **known host path** that both the controller and env pods address.

## The sandbox AppArmor profile

A headless session created with `sandbox`, `sandboxWritableDirs` or `sandboxReadOnlyCwd` runs its
`claude` — and each `cexec` it issues, in the tool sidecar — inside a user and mount namespace the
worker builds, every mount outside the session's write scope remounted read-only
([sandbox.md](../../worker/docs/sandbox.md), [worker-api.md](../api/worker-api.md)). A container can only do that under an AppArmor profile
that lets it mount inside a user namespace it owns, and neither stock choice does. Ubuntu 24.04's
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
