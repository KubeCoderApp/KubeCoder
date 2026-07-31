# The controller pod's containers

The controller pod runs **four** containers. Three sit on the Service path behind the `ingress` front
door ([controller-ingress.md](controller-ingress.md)); the fourth rides alongside them off that path
entirely, reachable only over pod loopback.

| Container | Image | Port | What it is |
| --- | --- | --- | --- |
| `ingress` | `kubecoder-ingress` | 8090 | the pure-routing nginx that owns the Service's `targetPort` |
| `kubecoder-controller` | `kubecoder-controller` | 8080 | the FastAPI control plane |
| `manual` | `kubecoder-manual` | 8081 | static nginx over the built [operator manual](../conventions/operator-manual.md) |
| `tunnel-reclaim` | `kube-coder-tunnel-reclaim` | 8092, loopback | the dev-tunnel reclaim actuator |

All four are `registry:5000` images and all four must be in the registry **before** the chart rolls.
They share one pod, so a missing sidecar image is not a missing feature — it is a control-plane
outage.

## A sidecar must not be able to take the control plane out of the Service

A pod is an eligible Service endpoint only when *every* container is ready. That single rule decides
which container gets a readiness probe:

- **`kubecoder-controller`** — readiness `/readyz`, liveness `/healthz`, both on 8080, plus a
  **`startupProbe`** on `/healthz` (`periodSeconds: 10` × `failureThreshold: 12`) giving the boot a
  deliberate **~2 min** budget instead of the ~30 s the k8s probe defaults allow. It needs one: the
  boot passes that scale with the number of envs on the node — the watch baseline, the
  tunnel-reservation reaper, the recovery kick, the shared-repo GC — all run *before* uvicorn binds
  `:8080`, so on a full fleet the port is closed for a while (probes get connection-refused, not a
  `503`) and the default budget would kill the container and crash-loop it mid-boot. A `startupProbe`
  suspends both probes below it until it first succeeds, so it can only ever make the pod join the
  Service **later** than `/readyz` alone would have, never earlier. No other container here has a
  fleet-scaling startup, so none carries one.
- **`ingress`** — readiness and liveness on its own `= /health` at 8090. Shared fate is correct here:
  if the door is shut the pod genuinely cannot serve anything.
- **`manual`** — **liveness only**, on `/health` at 8081. A readiness probe would let a crash-looping
  docs sidecar drop the whole pod out of the Service, taking the API away from the bot, the MCP
  adapter and every env pod. Liveness-only gives the property wanted: a wedged manual is restarted,
  `/help*` fails while it is down, the controller keeps serving.
- **`tunnel-reclaim`** — **no probes at all**. No readiness, for the same shared-fate reason as
  `manual`; and no `httpGet` liveness either, because its listener is loopback-bound and the
  kubelet's probe dials the pod IP.

## The reclaim actuator

`tunnel-reclaim` is a private actuator, not a front-door concern: it binds **`127.0.0.1:8092` only**
— no Service, no ingress route, no published port — and runs the stock `code` CLI behind a small
Flask app. The controller's reaper POSTs an env's `code_tunnel.json` to
`http://127.0.0.1:8092/unregister` over pod loopback and the sidecar runs `code tunnel unregister` to
release that tunnel reservation. The ledger, the cap and the confirmation gating are the controller's
[tunnel reservations](../../controller/docs/lifecycle/tunnel-reservations.md).

It mounts **one file, read-only**: the shared account `token.json`, bound in by `subPath`
(`system/home/.vscode-cli-shared/token.json`) from the same ZFS-share PVC the controller already
carries. That is the entire login it needs — every per-env `code_tunnel.json` arrives in the POST
body — so it takes no per-env mounts and holds no write access to `/zfs`.
