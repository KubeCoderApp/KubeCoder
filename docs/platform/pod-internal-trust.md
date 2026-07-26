# Pod-internal trust model

An env pod runs the dev container beside whatever sidecars the manifest and config select — catalog
**service** sidecars, **tool**/**toolchain** sidecars, an optional isolated **kaniko** build sidecar,
an optional **Samba** sidecar — plus init containers, all sharing one network namespace and one PID
namespace. This is who inside that pod is trusted with what, and why the two residuals that leaves
are accepted rather than closed (D136).

## The premise: single-operator trust

Manifests are operator-authored and every image is operator-chosen, so the threat model has **no
attacker inside the pod**. The boundary the composition draws is about **blast radius** — how far a
compromised *third-party* image can reach — not about defending KubeCoder against the operator's own
repo. Read every "withheld from" below as bounding a supply-chain compromise, not as sandboxing a
hostile tenant.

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

- **The Kubernetes ServiceAccount token reaches the dev container alone.** Automount is off pod-wide
  and the credential is projected read-only into the dev container, the one container whose `cexec`
  calls the API server. Withholding it is what stops the per-env `create pods/exec` Role from
  becoming an escalation path for a compromised sidecar
  ([exec-rbac.md](../../controller/docs/kubernetes/exec-rbac.md)).
- **The `KUBECODER_*` control and env tokens** reach the dev container and every tool/toolchain
  sidecar, kubelet-set so nothing in a container can spoof them
  ([pod-env.md](../../controller/docs/kubernetes/pod-env.md#the-kubecoder_-platform-block-on-tool-sidecars-d181)).
  Service, kaniko, Samba and init containers receive none, and `cexec` forwards none either — its env
  mirror drops the whole `KUBECODER_` prefix
  ([cexec-env-mirror.md](../../worker/docs/cexec-env-mirror.md)).
- **The manifest `secrets` and `GH_TOKEN`** reach the dev container only. The Samba sidecar carries
  its own dedicated single-key SMB credential and nothing else.
- **The shared home and `/work`** go to the dev container and the tool/toolchain sidecars, because a
  `cexec` into a tool sidecar is meant to look like the dev box (D117). Kaniko and Samba mount
  `/work` alone, both as root; catalog service sidecars mount neither, only their own data volume.

## What every co-pod container is trusted with anyway

Two things are shared pod-wide and deliberately so, and they are what make the withholding above
**defense-in-depth rather than a hard wall**:

- **One network namespace.** A `127.0.0.1` bind is therefore *pod*-scoped, not *container*-scoped:
  the worker's unauthenticated session (`:44556`) and MCP (`:44557`) listeners are reachable from
  **every** co-pod container. What the loopback bind buys is exclusion of **off-pod** callers — the
  same request against the pod IP is a 404 (D071/D074); what it does not buy is isolation of the dev
  container from its sidecars. Neither surface hands back a projected secret — the session routes
  return session and cwd data, the MCP tools only forward a notification onto the hub — but a co-pod
  caller can drive session lifecycle and forge notification forwards
  ([localhost-subpath.md](../../worker/docs/api/localhost-subpath.md),
  [mcp-server.md](../../worker/docs/api/mcp-server.md)).
- **One PID namespace** (`shareProcessNamespace`, D117), kept because `cexec` into a tool sidecar
  requires it. Every container can see, signal and read `/proc/<pid>/environ` of every other
  container's processes.

## The two accepted residuals

Under the single-operator model these are documented rather than fixed:

1. **`/proc/<dev-pid>/environ`.** A compromised **root** service sidecar can read the dev container's
   process environment through the shared PID namespace and recover its secret env vars — `GH_TOKEN`,
   the control token, the manifest `secrets`. Removing the shared PID namespace would break `cexec`;
   moving secrets out of env vars is a redesign this model does not attempt.
2. **Co-pod-reachable loopback surfaces.** The two unauthenticated listeners trust every co-pod
   container by construction. This stays a documentation boundary: no per-pod auth, token or uid is
   written on either surface.

Both are supply-chain scenarios against operator-chosen images, and the mitigation D136 leans on is
**version-pinning the catalog service images** (D145) so an operator-chosen image is not silently
replaced. That mitigation is **not in force**: the `controllerConfig`-sourced images run
`imagePullPolicy: Always` as a logged interim override, which for the six third-party catalog images
(`postgres:18`, `opensearchproject/opensearch:2`, `rabbitmq:4.3-management`, `minio/minio`,
`kaniko:debug`, `busybox:musl`) *increases* exposure to exactly this path until version pinning
lands.

## Not covered here

The `cexec` argv-inlined-secrets residual — `cexec` writes the mirrored env as literal `export`
text in the command it execs — is a separate open item awaiting a redesign of the `cexec` mechanism;
its settled analysis is parked at
`../KubeCoderSpecs/slices/backlog/125_cexec_exec_daemon/065_r6_cexec_redesign.md`. The Samba
sidecar's own root plus shared-PID exposure and its LAN-narrow mitigation are
[samba-work-share.md](samba-work-share.md). The system-level directional rules — which component may
dial which — are [topology.md](../architecture/topology.md).
