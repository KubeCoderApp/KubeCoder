# The controller pod's containers

Three containers of the controller pod sit on the Service path behind the `ingress` front door
([controller-ingress.md](controller-ingress.md)). A fourth rides alongside them off that path entirely,
reachable only over pod loopback. The chart adds it only where `controllerConfig.codeTunnel` switches
the VS Code tunnel on, since nothing holds a reservation to release without one.

| Container | Image | Port | What it is |
| --- | --- | --- | --- |
| `ingress` | `kubecoder-ingress` | 8090 | the pure-routing nginx that owns the Service's `targetPort` |
| `kubecoder-controller` | `kubecoder-controller` | 8080 | the FastAPI control plane |
| `manual` | `kubecoder-manual` | 8081 | static nginx over the built [operator manual](../conventions/operator-manual.md), plus the desktop extension's published VSIX and version manifest on a path of their own ([vscode-desktop/docs/packaging.md](../../vscode-desktop/docs/packaging.md)). Where the deployment hands it no address of KubeCoder's, it also [asks the controller for one](../conventions/operator-manual.md#an-instances-own-names-are-written-into-what-it-serves-d261), over pod loopback |
| `tunnel-reclaim` | `kubecoder-tunnel-reclaim` | 8092, loopback | the dev-tunnel reclaim actuator |

This repository builds all four, and every one the pod runs must be in the registry **before** the
chart rolls. They share one pod, so a missing sidecar image is not a missing feature — it is a
control-plane outage.

## A sidecar that isn't running takes the control plane out of the Service

A pod is an eligible Service endpoint only when *every* container is ready, and a container that isn't
running is never ready, with a readiness probe or without one. So a sidecar that crash-loops takes the
API away from the bot, the MCP adapter and every env pod for as long as it waits for its next start.
No probe setting prevents that: a sidecar's start has to succeed.

What a readiness probe adds is the time in which a container runs and doesn't answer. That decides
which container gets one:

- **`kubecoder-controller`** — readiness `/readyz`, liveness `/healthz`, both on 8080, plus a
  **`startupProbe`** on `/healthz` (`periodSeconds: 10` × `failureThreshold: 12`) giving the boot a
  deliberate **~2 min** budget instead of the ~30 s the k8s probe defaults allow. It needs one: the
  boot passes that scale with the number of envs on the node — the watch baseline, the
  tunnel-reservation reaper, the stuck-env kick — all run *before* uvicorn binds `:8080`, so on a full
  fleet the port is closed for a while (probes get connection-refused, not a `503`) and the default
  budget would kill the container and crash-loop it mid-boot. A `startupProbe`
  suspends both probes below it until it first succeeds, so it can only ever make the pod join the
  Service **later** than `/readyz` alone would have, never earlier. No other container here has a
  fleet-scaling startup, so none carries one.
- **`ingress`** — readiness and liveness on its own `= /health` at 8090. Shared fate is correct here:
  if the door is shut the pod genuinely cannot serve anything.
- **`manual`** — **liveness only**, on `/health` at 8081. A readiness probe would take the whole pod
  out of the Service for as long as a wedged manual doesn't answer. With liveness alone `/help*` and
  `/desktop/*` fail until the kubelet restarts it, the controller keeps serving meanwhile, and the
  pod is out of the Service for the restart alone.
- **`tunnel-reclaim`** — **no probes at all**. No readiness, for the same shared-fate reason as
  `manual`; and no `httpGet` liveness either, because its listener is loopback-bound and the
  kubelet's probe dials the pod IP.

## The reclaim actuator

`tunnel-reclaim` is a private actuator, not a front-door concern: it binds **`127.0.0.1:8092` only**
— no Service, no ingress route, no published port — and runs the stock `code` CLI behind a small
Flask app ([tunnel-reclaim/docs/index.md](../../tunnel-reclaim/docs/index.md)). The controller's
reaper POSTs an env's `code_tunnel.json` to `http://127.0.0.1:8092/unregister` over pod loopback and
the sidecar runs `code tunnel unregister` to release that tunnel reservation. The ledger, the cap and the confirmation gating are the controller's
[tunnel reservations](../../controller/docs/lifecycle/tunnel-reservations.md).

Its only mount is the shared account login, read-only
([the pod's volume set](#the-pods-volume-set)). That is the entire login it needs — every per-env
`code_tunnel.json` arrives in the POST body — so it takes no per-env mounts and holds no write access
to `/zfs`. The chart mounts the directory and not the `token.json` in it: on a fresh install that file
comes with the first tunnel login, and the kubelet would put a directory of its name in the way.

## The pod's volume set

Every mount the chart declares is on `kubecoder-controller` or `tunnel-reclaim`: `ingress` and `manual`
serve from their own images and have none.

| Mount | Volume | Container | What it is |
| --- | --- | --- | --- |
| `/zfs` | the directory of the environments' share, or a claim on it | `kubecoder-controller` | the env-storage share, read-write |
| `/vscode-cli-shared` | the same, `subPath` `system/home/.vscode-cli-shared` | `tunnel-reclaim` | the shared VS Code account login, read-only |
| `/etc/kubecoder` | ConfigMap `kubecoder-controller-config` | `kubecoder-controller` | the rendered `controller.yaml` `KUBECODER_CONFIG` names, read-only |
| the directory of `KUBECODER_STEP_CA_ROOT` | ConfigMap `kubecoder-step-ca-root` | `kubecoder-controller` | the step-ca root certificate that variable names, read-only — there only with a configured `sshd.stepCa`, which refuses startup unless the controller can read a file there |
| `/run/kubecoder` | `emptyDir` with `medium: Memory` and `sizeLimit: 10Mi` | `kubecoder-controller` | writable scratch for secret material handed to a subprocess as a file |

One more volume is not the chart's: the pod runs under `serviceAccountName: kubecoder-controller`
and never sets `automountServiceAccountToken: false`, so the kubelet projects a `kube-api-access-*`
volume into **every** container at `/var/run/secrets/kubernetes.io/serviceaccount`. That token
is what the controller's Kubernetes client authenticates with
([imperative-client.md](../../controller/docs/kubernetes/imperative-client.md)), and it is reachable
from the containers that do not need it — the opposite of the env pod, where the automount is
off and no container holds a Kubernetes credential
([mounts.md](../../controller/docs/kubernetes/mounts.md), D136).

What the share is and who else sees it is [shared-home.md](shared-home.md); what it means for the node
this pod runs on is [node-placement.md](node-placement.md), and the tree inside it is
[storage-and-metadata.md](../../controller/docs/state/storage-and-metadata.md).

The chart renders the controller's configuration file into that ConfigMap, and the file's checksum into
the pod template's annotations. It is `controllerConfig` as it stands, with the references of the
worker, vsix and Samba images filled in where they are left out, and `sshd.enabled` set. The controller
reads the file once, at startup, so a changed value reaches it only in a new pod, and the annotation is
what makes every change roll one. The fresh pod parses the whole config again against the image it runs
([config-model.md](../../controller/docs/config/config-model.md)).

`/run/kubecoder` exists for the one thing the controller cannot pass a subprocess in memory: the
step-ca provisioner password, written into a per-call dir for the length of one
`step ssh certificate` call
([ssh-host-identity.md](../../controller/docs/state/ssh-host-identity.md)). `medium: Memory` keeps
that material off node disk; a tmpfs page is charged against the pod's memory limit, so the volume
carries an explicit cap.

**The env pod's `/run/kubecoder` is a different volume that happens to share the path.** There, a
node-backed per-pod `emptyDir` holds the `env-name` file the worker writes and every parity sidecar
reads ([mounts.md](../../controller/docs/kubernetes/mounts.md)) — different pod, different backing,
different writer, and nothing passes between the two.
