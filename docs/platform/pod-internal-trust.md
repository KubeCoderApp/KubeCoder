# Pod-internal trust model

Every env pod runs the dev container beside the sidecars the manifest and config select — catalog
**service** sidecars, **tool**/**toolchain** sidecars, an optional isolated **kaniko** build sidecar,
an optional **Samba** sidecar (D139) — plus init containers, all in one network namespace and one PID
namespace. This topic — the KubeCoder **pod-internal trust model** (D136) — states who inside that pod
is trusted with what, and why the two residuals that leaves are accepted rather than closed.

## The premise: single-operator trust

Manifests are operator-authored and every image is operator-chosen, so the threat model has **no
attacker inside the pod**. The boundary the composition draws is about **blast radius** — how far a
compromised *third-party* image (a catalog service, a base image) can reach — not about defending
KubeCoder against the operator's own repo. Read every "withheld from" below as *bounding a
supply-chain compromise*, not as sandboxing a hostile tenant.

## Who holds what

The composer hands each container only what it needs, so the crown jewels concentrate in the dev
container:

| Container | SA token | `KUBECODER_*` tokens | `secrets` + `GH_TOKEN` | shared home | `/work` |
| --- | :---: | :---: | :---: | :---: | :---: |
| dev | ✓ | ✓ | ✓ | ✓ | ✓ |
| tool / toolchain sidecar | — | ✓ | — | ✓ | ✓ |
| catalog service sidecar | — | — | — | — | — |
| kaniko build sidecar | — | — | — | — | ✓ |
| Samba sidecar | — | — | — | — | ✓ |
| init containers | — | — | — | — | — |

- **The k8s ServiceAccount token reaches the dev container alone** — automount is off pod-wide and the
  credential is projected read-only into the dev container, the one container whose `cexec` calls the
  API server. Withholding it is what stops the per-env `create pods/exec` Role from becoming an
  escalation path for a compromised sidecar. Mechanism:
  [exec-rbac.md](../../controller/docs/kubernetes/exec-rbac.md).
- **The `KUBECODER_*` control and env tokens** reach the dev container and every tool/toolchain
  sidecar, kubelet-set so nothing in a container can spoof them; service, kaniko, Samba and init
  containers receive none, and the worker's `cexec` forwards none (it drops the whole `KUBECODER_*`
  prefix from its env mirror). Both halves:
  [pod-env.md](../../controller/docs/kubernetes/pod-env.md#the-kubecoder_-platform-block-on-tool-sidecars-d181)
  and [cexec.md](../../worker/docs/cexec.md).
- **The manifest `secrets` and `GH_TOKEN`** reach the dev container only; the Samba sidecar carries its
  own dedicated single-key SMB credential and nothing else.
- **Shared home and `/work`** go to the dev + tool/toolchain sidecars (D117 — a `cexec` into a tool
  sidecar looks like the dev box); kaniko and Samba mount `/work` only, both as root; catalog service
  sidecars mount neither (only their own data volume). The kaniko and init containers run to
  completion / as root but carry none of the tokens or secrets above.

## What every co-pod container is trusted with anyway

Two things are shared pod-wide and deliberately so — and they are what make the withholding above
**defense-in-depth, not a hard wall**:

- **One network namespace.** A `127.0.0.1` bind is therefore *pod*-scoped, not *container*-scoped: the
  worker's unauthenticated session (`:44556`) and MCP (`:44557`) listeners are reachable from **every**
  co-pod container, not just the dev container. What the loopback bind buys is exclusion of **off-pod**
  callers — a request against the pod IP is a 404 (D071/D074); what it does **not** buy is isolation of
  the dev container from its sidecars. Neither surface hands back a projected secret — the session
  routes return session/cwd data and the MCP tools only forward a notification onto the hub — but a
  co-pod caller can drive session lifecycle (create/end) and forge notification/clear forwards.
  Mechanism: [localhost-subpath.md](../../worker/docs/api/localhost-subpath.md),
  [mcp-server.md](../../worker/docs/api/mcp-server.md).
- **One PID namespace** (`shareProcessNamespace`, D117), kept because `cexec` into a tool sidecar
  requires it. Every container can see, signal, and read `/proc/<pid>/environ` of every other
  container's processes.

## The two accepted residuals

Under the single-operator model these are documented rather than fixed:

1. **`/proc/<dev-pid>/environ`.** A compromised **root** service sidecar can read the dev container's
   process environment through the shared PID namespace and recover its secret env vars (`GH_TOKEN`,
   the control token, the manifest `secrets`). Removing the shared PID namespace would break `cexec`
   (D117); moving secrets out of env vars is a redesign this model does not attempt.
2. **Co-pod-reachable loopback surfaces.** The two unauthenticated listeners above trust every co-pod
   container by construction; this stays a documentation boundary — no per-pod auth, token, or uid is
   written on either surface.

Both are supply-chain scenarios against operator-pinned images, mitigated by **version-pinning the
catalog service images** (D145) so an operator-chosen image is not silently replaced. That mitigation
is **not fully in force today**: D145's slice-100 amendment runs `imagePullPolicy: Always` on the
`controllerConfig`-sourced images as a logged interim override, which for the six third-party catalog
images (`postgres:18`, `opensearchproject/opensearch:2`, `rabbitmq:4.3-management`, `minio/minio`,
`kaniko:debug`, `busybox:musl`) *increases* exposure to exactly this supply-chain path until version
pinning lands.

## Not covered here

The `cexec` argv-injection residual is a separate, still-open item — the descoped R6 work parked in
`../KubeCoderSpecs/handovers/065_r6_cexec_redesign.md`. The Samba sidecar's own root + shared-PID
exposure and its LAN-narrow mitigation live in [samba-work-share.md](samba-work-share.md) (follow-up
#137). The system-level directional/trust rules — which component may dial which — are in
[topology.md](../architecture/topology.md).
