# Proving an image change live

Two of KubeCoder's deployables have no controller or bot code to drive through the API — the worker
binary and the env images. Checking them live means getting the new image in front of a pod, which
neither the API nor a chart bump does on its own. The access spine these build on is
[live-verification.md](live-verification.md).

## Putting a just-built worker in front of a check

A worker image arriving through the normal deploy path needs no help: a deploy restarts every
running env by itself ([deploy-operations.md](deploy-operations.md)). A worker image built
*without* a deploy does not reach a running pod — the binary comes from a read-only ImageVolume
whose reference is a floating tag resolved at **pull** time
([worker-delivery.md](../../controller/docs/kubernetes/worker-delivery.md)), so only a fresh pod
picks up the moved tag.

Cycle the env — `POST …/stop` then `POST …/start` — and confirm the swap by comparing the pod's
worker ImageVolume digest before and after. That is the standard way to put a just-built worker in
front of a live check.

## An env-image change, via a throwaway pod

An env *image* change (`registry:5000/kube-coder-dev:latest`, a toolchain image) exercises only the
image contents, so building a whole env is overkill. Launch a throwaway pod from the floating tag
and `exec` the probes into it. Give it the same pod-level securityContext the controller composes —
`runAsUser`, `runAsGroup` and `fsGroup` all `1000`, the shared-home uid — so the probe sees the real
uid context, plus the srvk8s4 toleration and selector
([node-placement.md](../platform/node-placement.md)):

```yaml
apiVersion: v1
kind: Pod
metadata: { name: img-probe, namespace: kubecoder-prd }
spec:
  securityContext: { runAsUser: 1000, runAsGroup: 1000, fsGroup: 1000 }
  tolerations:
    - { key: homelab.local/performance, operator: Equal, value: high, effect: NoSchedule }
  nodeSelector: { homelab.local/performance: high }
  restartPolicy: Never
  containers:
    - name: probe
      image: registry:5000/kube-coder-dev:latest
      imagePullPolicy: Always
      command: ["sleep", "infinity"]
```

The whole cycle runs through the `iac` toolchain sidecar, which is where `kubectl` lives
([live-verification.md](live-verification.md)):

```bash
cexec iac kubectl -n kubecoder-prd apply -f /tmp/img-probe.yaml
cexec iac kubectl -n kubecoder-prd exec img-probe -- <probe>
cexec iac kubectl -n kubecoder-prd delete pod img-probe
```

The manifest can be written from the dev container: `/tmp` is one shared emptyDir across the dev
container and every tool sidecar (D117), so the sidecar reads the same file. No chart bump is
involved: a DockerImages build moves `:latest` and `imagePullPolicy: Always` makes the probe pod
resolve it directly. Because the DockerImages set is not stage-split, that same image is already
what both stages' env pods will pull ([stages.md](stages.md)).
