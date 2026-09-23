# The env Pod

The Pod object `PodComposer` composes for an environment: its identity, placement, pod-level fields,
annotations, and the dev container. The other objects it emits per env are the env ConfigMap
([env-configmap.md](env-configmap.md)), the control-token Secret and kubeconfig projections
([secrets-and-kubeconfig.md](secrets-and-kubeconfig.md)), the env-tier LoadBalancer Service
([env-exposure.md](env-exposure.md)) and the per-port HTTPS front Services
([https-offload.md](https-offload.md)). What goes *into* the Pod is split by subject: mounts
([mounts.md](mounts.md)), the home stack ([home-and-overlays.md](home-and-overlays.md)), the worker
binary ([worker-delivery.md](worker-delivery.md)), environment variables ([pod-env.md](pod-env.md))
and the sidecars with their init ordering ([sidecars.md](sidecars.md)).

`compose()` makes no cluster read of its own: the admissible catalog secret names arrive as its
`catalog_names` argument, resolved once per attempt by `PodComposer.catalog_names()` — this module's
only I/O, and the reason composition belongs on the bring-up and restart-validation paths alone
([manifest-guards.md](../lifecycle/manifest-guards.md),
[admission.md](../lifecycle/admission.md)).

## The dev container is the profile's raw container spec (D030)

`_dev_container` shallow-copies `profile.mainContainer` — image, name, resources, everything the
operator authored ([config-model.md](../config/config-model.md)) — and fills in exactly five keys:

- **`args`** — `[/opt/kubecoder/bin/worker]`; the daemon is launched by invoking the binary under the
  name `worker`, with no subcommand ([worker-delivery.md](worker-delivery.md)).
- **`env`** — the platform block, the merged user `env`, the deployment-wide secret refs and the
  manifest's own ([pod-env.md](pod-env.md)); **`volumeMounts`** — [mounts.md](mounts.md).
- **`ports`** — the control port (`CONTROL_PORT = 44555`, named `control`), then the in-pod sshd
  listener (`44522`, named `ssh`) where the deployment enables the SSH transport, then one entry per
  manifest app port. Both platform ports are deliberately high and reserved: every container shares
  the pod's network namespace, so neither may collide with a catalog service's port or an app port.
  44522 rather than the conventional 2222 for that reason — a project could legitimately expose
  2222 — and the env Service publishes 22 onto it, so nothing in the pod binds a privileged port and
  the pod-level `runAsUser` is untouched ([the sshd capability](../../../worker/docs/capabilities/sshd.md)).
- **`readinessProbe`** — `GET /readyz` on the control port, 5 s delay, 5 s period,
  `failureThreshold: 60`. What lets a slow first setup finish is that the composer adds **no**
  liveness and **no** startup probe: a readiness probe never restarts a container, and the pod
  simply stays not-`Ready` until `/readyz` first answers, however long that takes. The threshold ×
  period is *post*-ready tolerance — five minutes of failing probes before an env that went sick is
  taken out of its Service. Both halves are pinned by a pod-composition test, whole-`readinessProbe`
  equality included, along with the tie between the probed port, the `KUBECODER_CONTROL_PORT` the
  worker is handed, the declared `control` containerPort and `worker_client.CONTROL_PORT`. The
  dev container starts as a verbatim copy of the profile's `mainContainer` (D030), so a
  chart-supplied liveness probe would ride through untouched; the deployed chart declares none.

The profile's own `name` names the container; the composer never sets one, and a name-less profile
contributes no name to the reserved-name check ([sidecars.md](sidecars.md)).

## Every container runs as the configured home uid (D056)

`StorageConfig.home_uid` (`config.py`, default `1000`) is where "env pods run as uid 1000" is
established. `_pod` reads it and stamps it into the **pod-level** `securityContext` as `runAsUser`,
`runAsGroup` **and** `fsGroup`, all three the same uid (D050/D056/D061) — so the dev container and
every sidecar inherit one identity and no builder sets a per-container uid. It is the same uid that
owns the shared home on disk ([storage-and-metadata.md](../state/storage-and-metadata.md)), which is
what makes one home usable from every env pod.

`fsGroup` carries a second load: it group-owns the volumes the kubelet sets up, so a non-root
container reads and writes mounts nothing chowned for it. The projected service-account files
([mounts.md](mounts.md)) and the `/etc/claude-code` emptyDir under root-owned `/etc`
([home-and-overlays.md](home-and-overlays.md)) both rely on that rather than on an image change or a
startup `chmod`.

Exactly three containers the composer builds itself override the uid to root, each because it does
something the env uid cannot: the **home-seed init**, so `cp -a` preserves times and ownership onto
the shared-home mountpoint and `chmod` reaches the shared `/tmp`'s root-owned mount root
([home-and-overlays.md](home-and-overlays.md)); the **samba sidecar**,
because `smbd` binds the privileged port 445 and its init script runs `useradd`/`smbpasswd`
([samba-work-share.md](../../../docs/platform/samba-work-share.md)); and the **image-builder
sidecar**, because kaniko's executor unpacks image layers into its own root filesystem
([sidecars.md](sidecars.md)).

A **catalog** entry can override it too, and the composer neither adds that nor questions it: a
service's or toolchain's `container` is copied verbatim, so a `securityContext` authored there wins
over the pod-level one ([catalogs.md](../config/catalogs.md)). The recurring reason is the uid
itself — a third-party image usually carries no `/etc/passwd` entry for it, so anything that resolves
the calling user (a database entrypoint, an Erlang runtime, a git library committing as *somebody*)
fails on a name lookup rather than on a permission. `runAsUser: 0` on the entry is what the operator
writes for that, and several shipped service entries carry it.

## Placement is stamped, because nothing pins the pod implicitly

`_affinity` renders `placement.nodeAffinity` into a required node-affinity term set and
`_tolerations` renders `placement.tolerations` verbatim, both straight from `controllerConfig`, so
repointing the labels repoints placement with no code change. The design those values encode — the
`static-zfs-pv` storage anchor and the `homelab.local/performance=high` toleration the dedicated node
requires — is [node-placement.md](../../../docs/platform/node-placement.md) (D050). Env pods mount
hostPath subdirectories rather than a PVC, so the stamp is the *only* thing that places them.

## Pod-level fields

- **`shareProcessNamespace: true`** (D117) — one PID namespace for every container, so a `cexec`
  session in a tool sidecar sees and can signal the dev container's processes and vice-versa, like a
  single-machine dev box. It is what makes tool-container parity a full likeness rather than a
  filesystem one ([sidecars.md](sidecars.md)), and being pod-wide it is also the one parity property
  a service sidecar gets.
- **`enableServiceLinks: false`** (D105) — the kubelet injects no Docker-link-style variables
  (`<SVCNAME>_SERVICE_HOST`, `<SVCNAME>_PORT`, `<SVCNAME>_PORT_8080_TCP*`) for in-namespace Services.
  Nothing in KubeCoder reads them — the parts talk REST over DNS — so they are pure clutter that
  collides visually with the real `KUBECODER_*` block ([pod-env.md](pod-env.md)). The flag is
  pod-level, so one setting covers every container, and the chart sets it on the controller and bot
  pods too, so it holds for every KubeCoder pod.
- **`automountServiceAccountToken: false`** (D136) keeps the kubelet from injecting a token anywhere.
  The pod names **no** `serviceAccountName` at all — the kubelet defaults it — because nothing in the
  pod calls the API server and so no container has any use for a credential
  ([mounts.md](mounts.md)).
- **`restartPolicy: Always`.**

## The pod's one controller-internal annotation

`kubecoder.local/deployment-id` (D156) is the only annotation the composer writes onto the **Pod**,
and it is not a wire contract. (The Services it composes carry annotations of their own, from the
deployment's exposure config — [env-exposure.md](env-exposure.md).) It is **unconditional** — every
env pod, always. The composer takes the id at construction as a *required* parameter, so no
composition root can ship an unstamped pod by omission, and it writes the value verbatim onto the
Pod alone rather than through
the shared per-env `_meta`, because the pod is the only object anything reads it back off. What the
id is, who reads it and what the roll does with it are
[upgrade-roll.md](../lifecycle/upgrade-roll.md).

## Every composed container books a memory request of 0 (D124)

Per-node capacity is governed **solely** by the environment count cap
([admission.md](../lifecycle/admission.md)), so a composed pod must not let memory *requests* gate
scheduling. `_zero_memory_request` runs as a single post-pass over the assembled `initContainers` +
`containers` — the one seam all six container builders converge on, so no builder can ship a
request-booking container by omission. The rule: a container that declares `resources.limits.memory`
and no explicit `resources.requests.memory` gets `requests.memory: "0"`. Limits are retained, so
per-container usage stays capped; only the scheduler-facing request is zeroed.

**Composition is the only place this can be done.** The API server's defaulting pass mirrors `limits`
→ `requests` *before* admission plugins run, so a namespace `LimitRange` carrying
`defaultRequest.memory: "0"` finds the request already set and skips the container — it can never
zero a container that declares a limit. Without the pass, a full-toolchain env pod books many times
what its dev container suggests, entirely from sidecar limits.

Three properties bound it:

- **Memory only.** No other resource key ever gains a request, so the composed pod stays a faithful
  rendering of what the profile and the manifest asked for.
- **An explicit request always wins**, including an explicit `"0"`. A container with no memory limit,
  or no `resources` block at all (the two run-to-completion inits), is left alone — Kubernetes
  defaults a request only *from* a limit. An **empty** `requests` is zeroed like an absent one: a
  bare `requests:` line parses to `None`, and treating that as opt-out would hand the container
  straight back to Kubernetes' mirroring on a spec that looks like it declined requests.
- **Copy-on-write.** The builders shallow-copy their containers, so a composed `resources` block is
  still the object living in `ControllerConfig`, shared by every env and every bring-up thread. The
  pass writes a new block instead of mutating that one, which would put an explicit request into the
  config itself — after which every later compose takes the preserve branch and quietly stops
  zeroing.

The result is a **deliberate overcommit**: limits cap what a container may use, the scheduler sees a
0 request, and the env count cap is the only scheduling gate. The accepted tail risk — node-level OOM
if enough envs run near their limits at once — is weighed in
[admission.md](../lifecycle/admission.md).
