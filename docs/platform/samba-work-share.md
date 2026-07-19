# Samba `/work` share

The controller can compose a **Samba sidecar** into every env pod so the operator can browse and
transfer an env's source tree over SMB from their desktop (D139). It shares **`/work` only** — the
env's source tree — read-write over authenticated SMB on 445/TCP.

## Controller-composed infrastructure, not a catalog service

Samba is **env-pod infrastructure the controller composes**, gated on a single optional config
block (`controllerConfig.samba`): when the block is set, **every** env pod gets the sidecar; when it
is absent, no env pod has it and composition is byte-for-byte unchanged. It is **not** a `services`
catalog entry and **not** manifest-selected — a repo cannot opt in or out, and there is no
per-manifest knob. The presence of the config block is the deployment-wide on/off switch.

That switch is **surfaced on the wire** (D170) so consumers do not have to assume samba is on: the
controller projects it onto every env snapshot as `capabilities.samba.enabled` (block present ⇒
`true`, absent ⇒ `false`), in the same projection seam that serves both surface-① reads and
surface-② event payloads. It is a one-bit signal — no host, share name, or port rides with it,
because the share is fixed at `/work` and the host is the env's existing `endpoints.dnsName`. Being
deployment-wide, it is identical on every env in a snapshot and is **not** gated on env status or
sidecar readiness; a consumer that renders the share applies its own status/reachability gates on
top.

It shares **`/work` only** (the source tree), read-write, over authenticated SMB on **445/TCP**. It
does **not** share the home (`/home/<user>`) or any other path, and it drops the legacy NetBIOS
ports (137/138/139) — only 445 is exposed.

## How it's wired

- An **initContainer** with `restartPolicy: Always` (a native sidecar), named `samba`, appended
  after the service/tool sidecars and before the always-last `home-seed` init.
- Runs as **root** (`securityContext.runAsUser: 0`, overriding the pod-level env uid): `smbd` binds
  the privileged port 445 and the init script runs `useradd`/`smbpasswd`.
- Mounts **only** `/work` (read-write) plus a chart ConfigMap projected as two `subPath` files —
  `smb.conf` at `/etc/samba/smb.conf` and an init script `00-make-users.sh` at
  `/docker-entrypoint-init.d/00-make-users.sh`. The configMap volume carries `defaultMode: 0o755`
  so the init script is **executable** — the samba image entrypoint execs it directly under
  `set -e`, so a non-executable script would abort before `smbd` ever binds.
- Projects a **dedicated single-key credential Secret** by reference via `envFrom.secretRef` (never
  copied — [secrets convention](../conventions/secrets.md), D031). The init script reads
  `PASSWORD_pvginkel` from it. Because that Secret holds only the one key, `envFrom` cannot
  over-project.
- Exposes 445 on the env's **existing** LoadBalancer Service (as the port named `samba`), reached at
  the env's existing `<env-id>.home` DNS name. A side effect: a previously **port-less** env (a bare
  claude-dev env reached only via the tunnel) now acquires a Service carrying just the samba port —
  the SMB share must be reachable.

## Ownership

Files are owned by the env user (uid 1000 / `ubuntu`) so they stay co-owned with the dev container.
This is enforced **chart-side** (in `smb.conf` and the make-users init script), not by controller
config — the controller threads no `home_uid` into the samba block.

## The real security posture

Samba here is a **meaningful exposure widening**, not a `/work`-only sandbox. The honest posture:

- Samba runs as **root** in the env pod.
- The env pod sets **`shareProcessNamespace: True`** (D117) and projects **`GH_TOKEN` + the env
  control token** into the dev container's process environment.
- Therefore an **`smbd` compromise** reaches **beyond `/work`**: to the dev container's environment
  (`GH_TOKEN`, the control token) and, as root under a shared PID namespace, to `ptrace` / full pod
  access. And `smbd` has a **pre-auth-RCE history**, so this exposure is **not** strictly
  credential-gated — reachability of the port is itself the risk, before any authentication.
- The controller's mitigations are **structural**: `/work`-only mount, the dedicated single-key
  Secret via `envFrom` (no over-projection), and no home / kubeconfig / catalog secret on the samba
  container. These bound what samba *itself* touches but do not undo the root + shared-PID exposure
  above.
- The **operational** mitigation is to keep the SMB exposure **as narrow as the operator's own
  reach**: LAN-only, never public, authenticated with the operator's own credential.
- A proper isolation design (dropping root, or removing the shared PID namespace exposure for this
  path) is an **open follow-up — Triage card #137**.

## Image

The sidecar image is `registry:5000/samba:latest` — a trusted **own image** (see
[cluster-quirks](cluster-quirks.md): `registry:5000` holds only the operator's own images) that
tracks the `:latest` tag and is **not pinned**. Slice 056, which would have digest-pinned it, was
cancelled, and the deploy-time digest resolution that does cover the controller + bot Deployments
cannot reach any `controllerConfig` image — this one and the two ImageVolumes (`images.worker`,
`images.localHome`) alike — because those are rendered into the ConfigMap wholesale rather than
interpolated into a template's `image:` line. So the tag genuinely floats: a rebuilt `samba:latest`
is picked up when an env pod is next created. That is the intended behaviour for an own image under
D145's interim Always-pull measure for the catalog set, not something the deploy holds back.
