# Samba `/work` share

Each env pod can carry a **Samba sidecar** that exposes that env's source tree over authenticated SMB
so the operator can browse and transfer it from their desktop (D139). It shares **`/work` only**,
read-write, on **445/TCP** — not the home, not any other path — and the pod and Service declare no
port but 445, so the legacy NetBIOS ports are absent.

`/work` means the same thing here as in the dev container, down to the mounts inside it: a repo the
project marks `shared: true` resolves over the share as the project's one clone, not as an empty
directory. That clone outlives the env — a Reset re-clones the env's own checkouts but leaves it
alone ([shared-repos.md](../../controller/docs/state/shared-repos.md)).

## Deployment-wide infrastructure, not a catalog service

Samba is **env-pod infrastructure the controller composes**, gated on one optional config block:
when `controllerConfig.samba` is set, **every** env pod gets the sidecar; when it is absent, no env
pod has it and pod composition is byte-for-byte unchanged. It is not a `services` catalog entry and
not manifest-selected — a repo can neither opt in nor out, and there is no per-manifest knob. The
presence of the block is the deployment-wide switch.

That switch is **surfaced on the wire** (D170) so a consumer need not assume: the controller projects
it onto every env snapshot as `capabilities.samba.enabled`, block present ⇒ `true`, absent ⇒ `false`,
through the one projection seam that serves both a surface-① read and the state its streams push. The
member is **required with no default anywhere on the path** — a default would let a future
`Capabilities` construction silently report "no samba" and vanish the feature with a green suite.

It is one bit and nothing more: no host, share name or port rides with it, because the share is
fixed at `/work` and the host is the one the env is reached at, `endpoints.host`. Being
deployment-wide it is identical on every env in a snapshot and is **not** gated on env status or
sidecar readiness — it means "composed", not "up", so a consumer that renders the share applies its
own reachability gates on top.

## How it reaches the operator's desktop

The share is exposed on the env's **existing** LoadBalancer Service as a port named `samba`, at the
env's existing name or IP address
([env-exposure.md](../../controller/docs/kubernetes/env-exposure.md)). One consequence: an env that
declares **no ports of its own** — a bare claude-dev env that publishes nothing itself — still gets
a Service, carrying just the samba port, because the share has to be reachable. The SSH transport
produces the same consequence from its own port, so a deployment running both leaves no port-less
env at all.

Credentials come from a **dedicated single-key Secret** (`kubecoder-samba-credential`), projected by
reference through `envFrom` and never copied ([secrets convention](../conventions/secrets.md),
D031); the chart's init script reads the share login's password from it. Because that Secret holds
exactly one key, `envFrom` cannot over-project. The rest of the container's composition — root, the
`/work`-only mount set, the two `subPath`-mounted config files — is
[sidecars.md](../../controller/docs/kubernetes/sidecars.md).

Files written over SMB are owned by the env user (uid 1000). The chart's `smb.conf` forces every file
operation to the samba image's `smb` account, which is uid/gid 1000 and so matches the pod's
`runAsUser`/`fsGroup`, keeping SMB-written files co-owned with the dev container. This is enforced
**chart-side**, in `smb.conf` and the make-users init script; the controller threads no `home_uid`
into the samba block. The image's defaults require SMB encryption and refuse anything below SMB2.

## The real security posture

Samba here is a **meaningful widening of exposure**, not a `/work`-only sandbox:

- `smbd` runs as **root** in the env pod.
- The pod sets **`shareProcessNamespace: true`** (D117) and projects `GH_TOKEN` and the env control
  token into the dev container's process environment.
- So an **`smbd` compromise reaches beyond `/work`**: to those secrets through
  `/proc/<pid>/environ`, and — as root under a shared PID namespace — to `ptrace` and full pod
  access ([pod-internal-trust.md](pod-internal-trust.md)).
- `smbd` has a **pre-auth-RCE history**, so this is **not** strictly credential-gated: reachability
  of the port is itself the risk, before any authentication.

The controller's mitigations are **structural** — the `/work`-only mount set, the dedicated
single-key Secret, and no home, kubeconfig or catalog secret on the samba container. What that set
bounds is a tier, not one env's folder: a shared repo is project-scoped, so the reach extends to the
clone the project's other environments work in. They bound what samba *itself* touches; they do not
undo the root plus shared-PID exposure above. The **operational**
mitigation is to keep the SMB exposure as narrow as the operator's own reach: LAN-only, never public,
authenticated with the operator's own credential. A proper isolation design — dropping root, or
removing the shared-PID exposure for this path — is an open follow-up.

## Image

The sidecar image is KubeCoder's own, `kubecoder-samba`, built from `samba/` in this repository
(D315). The chart's ConfigMap leans on three things in it: `/etc/samba/defaults.conf`, which its
`smb.conf` includes; the account `smb`, uid and gid 1000; and an entrypoint that runs each script in
`/docker-entrypoint-init.d` before `smbd`.

It is an app image, as the worker and vsix images are: `controllerConfig.samba.image` is composed as
written, never by digest, and the block holds no raw container dict, so it declares no
`imagePullPolicy`. A new one reaches an environment with the build that pins it or the promotion
that carries that pin, so production gets it together with the `smb.conf` it was tried with
([pod-composition.md](../../controller/docs/kubernetes/pod-composition.md#facility-images-are-composed-by-digest-and-no-pull-policy-is-forced-d274)).
