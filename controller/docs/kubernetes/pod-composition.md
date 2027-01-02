# The env Pod

The Pod object `PodComposer` composes for an environment: its identity, placement, pod-level fields,
annotations, the dev container, and the image references and pull policies every container carries.
The other objects it emits per env are the env ConfigMap ([env-configmap.md](env-configmap.md)), the
per-env control Secret and kubeconfig projections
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
operator authored ([config-model.md](../config/config-model.md)) — and fills in exactly five keys,
plus the sandbox AppArmor profile [below](#the-sandbox-apparmor-profile-is-stamped-over-an-authored-one-d294)
where the deployment names one:

- **`args`** — `[/opt/kubecoder/bin/worker]`; the daemon is launched by invoking the binary under the
  name `worker`, with no subcommand ([worker-delivery.md](worker-delivery.md)).
- **`env`** — the platform block, the merged user `env`, the deployment-wide plain values and secret
  refs, and the manifest's own secret refs ([pod-env.md](pod-env.md)); **`volumeMounts`** —
  [mounts.md](mounts.md).
- **`ports`** — the control port (`CONTROL_PORT = 44555`, named `control`), then the in-pod sshd
  listener (`44522`, named `ssh`) where the deployment enables the SSH transport, then the worker's
  listener for each port whose HTTPS it ends, without a name
  ([https-offload.md](https-offload.md#the-workers-numbers)), then one entry per manifest app port.
  The platform ports are deliberately high, and every container shares the pod's network namespace, so a
  manifest that declares a number from KubeCoder's range is refused
  ([manifest-validation.md](../../../packages/kubecoder-contracts/docs/manifest-validation.md#kubecoders-own-ports)).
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
([mounts.md](mounts.md)) and the `/etc/claude-code` emptyDir the policy-render init writes under
root-owned `/etc` ([home-and-overlays.md](home-and-overlays.md)) both rely on that rather than on an
image change or a startup `chmod`.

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
over the pod-level one ([catalogs.md](../config/catalogs.md)) — its one composer-owned key, a
toolchain's sandbox AppArmor profile, aside. The recurring reason is the uid
itself — a third-party image usually carries no `/etc/passwd` entry for it, so anything that resolves
the calling user (a database entrypoint, an Erlang runtime, a git library committing as *somebody*)
fails on a name lookup rather than on a permission. `runAsUser: 0` on the entry is what the operator
writes for that, and several shipped service entries carry it.

## The sandbox AppArmor profile is stamped over an authored one (D294)

Where `controllerConfig.sandboxAppArmorProfile` names a profile, `_confine` stamps
`securityContext.appArmorProfile: {type: Localhost, localhostProfile: <name>}` on the dev container,
every inline tool sidecar and every catalog toolchain sidecar — the containers a sandboxed headless
session's write-scope box is built in: its `claude`, and every `cexec` target
([sandbox.md](../../../worker/docs/sandbox.md)). The service, samba and image-builder sidecars and
the run-to-completion init containers are no `cexec` target and get none.

The stamp is merged into a **new** `securityContext`: the composer's `appArmorProfile` wins over one
the operator authored, and every other authored key survives. It has to win because `env.json`
carries the same name ([env-configmap.md](env-configmap.md)), and the worker reads it as the fact
that every container it may build a box in runs under that profile. The dict is new because
`main_container` and a toolchain's `container` are shallow copies of config-owned dicts, which no
composition writes to.

The profile is a node-level kernel object, so a container naming one its node has not loaded fails
to create and the environment does not start, whether or not a session ever asks for a box
([k3s-deployment.md](../../../docs/operations/k3s-deployment.md#the-sandbox-apparmor-profile)).
Unset, which is the default, nothing is stamped and the pod composes exactly as it would with no
such key.

## Placement is stamped, because nothing pins the pod implicitly

`_affinity` renders `placement.nodeAffinity` into a required node-affinity term set and
`_tolerations` renders `placement.tolerations` verbatim, both straight from `controllerConfig`, so
repointing the labels repoints placement with no code change. Without labels the term matches the
controller's own node by its name instead (D318), and a composer that was not given that name raises
`500 internal`. The design those values encode — where the share is, and the toleration a dedicated
node requires — is [node-placement.md](../../../docs/platform/node-placement.md) (D050). Env pods
mount hostPath subdirectories rather than a PVC, so the stamp is the *only* thing that places them.

## Pod-level fields

- **`shareProcessNamespace: true`** (D117) — one PID namespace for every container, so a `cexec`
  session in a tool sidecar sees and can signal the dev container's processes and vice-versa, like a
  single-machine dev box. It is what makes tool-container parity a full likeness rather than a
  filesystem one ([sidecars.md](sidecars.md)), and being pod-wide it is also the one parity property
  every service sidecar gets — beside the `/work` mount a service's `mountWork` adds.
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

## The pod's controller-internal annotations

A pod goes to the cluster with up to five annotations, and none is a wire contract. The composer
writes all but the secret checksums, which the bring-up adds to the pod it has just composed. (The
Services the composer emits carry annotations of their own, from the deployment's exposure config —
[env-exposure.md](env-exposure.md).)

- **`kubecoder.local/deployment-id`** (D156) is **unconditional** — every env pod, always. The
  composer takes the id at construction as a *required* parameter, so no composition root can ship
  an unstamped pod by omission, and it writes the value verbatim onto the Pod alone rather than
  through the shared per-env `_meta`, because the pod is the only object anything reads it back off.
  What the id is, who reads it and what the roll does with it are
  [upgrade-roll.md](../lifecycle/upgrade-roll.md).
- **`kubecoder.local/catalog-images`** (D274) is a JSON object from container name to the image its
  catalog entry wrote, present only when some container was composed at a digest (below).
- **`kubecoder.local/catalog-image-volumes`** (D274) is the same record for the image volumes, keyed
  by volume name, present only when one was composed at a digest — today the local-home volume
  (`home-local`) alone, the worker and vsix volumes being composed as written. It is an annotation
  of its own rather than more keys in the containers' one because a container and a volume may share
  a name, and `live` reads the containers' record by container name. A pod without it is a pod
  composed before the volume was recorded, and reports its containers' drift alone.
- **`kubecoder.local/overflow-lease`** (D283) is the id of the timer whose scheduled run started the
  env on an overflow slot above the node's cap, present only on the pod such a start composes —
  recovery mode's floor pod included, since it holds the same slot. No pod inherits it from the one
  it replaces: an explicit restart, any later start, composes without it. `live` reads it back as
  `LivePod.overflow_lease`, and the prompt runner, the gate's overflow count and the boot's lease
  stop key on it
  ([runs.md](../timers/runs.md#a-scheduled-run-may-start-above-the-cap-on-a-lease-d283)).
- **`kubecoder.local/secret-checksums`** (D312) is a JSON object holding a checksum of each Secret
  value the pod reads only at its start, on every env pod. What they are for and why nobody can test a
  guess against them is [secret-checksums.md](secret-checksums.md).

## Every composed container books a memory request of 0 (D124)

Per-node capacity is governed **solely** by the environment count cap, its timer overflow allowance
included ([admission.md](../lifecycle/admission.md)), so a composed pod must not let memory
*requests* gate scheduling. `_zero_memory_request` runs as a single post-pass over the assembled
`initContainers` + `containers` — the one seam all six container builders converge on, so no builder
can ship a request-booking container by omission. The rule: a container that declares
`resources.limits.memory` and no explicit `resources.requests.memory` gets `requests.memory: "0"`.
Limits are retained, so per-container usage stays capped; only the scheduler-facing request is
zeroed.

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

## Facility images are composed by digest, and no pull policy is forced (D274)

An env pod runs images of two classes, and they move differently.

- **KubeCoder, the app** — the nine images Build-Main pins (controller, bot, mcp, ingress, manual,
  tunnel-reclaim, worker, vsix, samba), the chart and the stage config. It changes on production
  only through a promotion (D178). **The worker and vsix image volumes and the Samba sidecar are its
  special case**: app images inside an environment. They are composed at their Build-Main pins as
  written, never resolved to a digest, and move only with a Build-Main or a promotion
  ([worker-delivery.md](worker-delivery.md)).
- **The environment facility** — what an environment is built from: the profile's dev image (the dev
  container and the two inits that run it), the selected services and toolchains, the image builder
  and the local-home volume. `PodComposer.facility_images` is that set for one manifest. It is
  volatile by design: a new build reaches every stage at the next environment start, with no
  promotion, no change to the deploy repository and no restart of a running environment.

**The controller forces no pull policy.** A catalog entry's declared `imagePullPolicy` reaches its
container unchanged, and the two inits that run the dev image take the profile `mainContainer`'s
policy along with its image. Samba, the image builder and the three image volumes carry none. Where nothing is
declared, Kubernetes' default applies — `Always` for `:latest` or an untagged reference,
`IfNotPresent` for any other tag or a digest — and image volumes follow the same rule. The one
policy the controller writes is the fallback's `Always`, below.

**Resolution.** The `digestRegistries` config key names the registries to resolve on: each entry's
`host` is a bare `host[:port]` compared verbatim with a reference's part before the first `/`, and
`plainHttp` sends the lookup to `http://`. The default is empty, which resolves nothing and composes
every reference as written; which registry to ask is the deployment's to say, and controller code
names none. Before a bring-up composes, `ImageDigestResolver.resolve` asks each facility reference
on a configured registry for its tag's digest — a `HEAD` on `/v2/<repository>/manifests/<tag>`
admitting the OCI and Docker v2 manifest and index types, with only a `sha256`
`Docker-Content-Digest` accepted — and the pod is composed with the tagless `<repository>@<digest>`,
which a node already holding it does not pull. The dev container and the two inits that run its
image share one answer, and composition itself does no network I/O. The lookups run in sequence
under one 5 s budget per bring-up (`LOOKUP_BUDGET_SECONDS`); a reference reached after it is spent
is not asked. A bring-up that falls back to the recovery floor asks only for references it has not
resolved yet, and the restart-validation candidate resolves nothing. Upstream registries are never
contacted, and author-supplied inline tool images are composed as their author wrote them. A
declared policy is kept on a digest-composed container, so a catalog entry on a configured registry
declares none: `Always` there sends every start back to the registry.

**The fallback and its cache.** No lookup failure fails a bring-up: no answer, a non-200, a missing
or non-`sha256` digest and a spent budget all fall back. A reference that did not resolve is
composed at the digest last recorded for it — the image the node most likely holds — and one with no
recorded digest is composed as written with `Always`, which a declared policy overrides. One warning
per resolve names each reference that fell back and what it fell back to. The record is the
ConfigMap `kubecoder-image-digests` in the controller's namespace (key `digests.json`, a JSON map
from reference to digest), so it outlives the controller restart every deploy and node roll brings.
It is labelled managed-by and carries no env-id; the watch lists pods and Services only, so it is
never read as an environment's state. Every resolving bring-up reads it; a write happens only when
its content changes, under a process lock, and keeps only the facility references the running config
names (`deployment_facility_images`). An unreadable ConfigMap means no recorded digests and no
write, a malformed one reads as empty and is rewritten, and a failed write is logged.

**The status reason stays on the tag.** A pulling container's status carries the reference it was
composed with, so the composer records each digest-composed container's catalog image in the
`kubecoder.local/catalog-images` annotation, and `live` reads it: "Downloading <image>" and "Image
pull failed: <image>" name the repository and tag, never a digest.

**A running pod's drift is reported, never acted on.** The two annotations, joined with the digest
each container's `image` and each image volume's `image.reference` carries (`LivePod.pinned_images`,
one `DigestPin(kind, name, image, digest)` per image, ordered by kind then name), are what
`GET /environments/{envId}/image-drift` compares with the registry: `ImageDigestResolver.drift` asks
each tag again under the same budget, reading and writing no cache, and names each container and
image volume whose tag has moved on, which `kc env describe` turns into a restart suggestion. Nothing restarts an
environment onto a new digest unasked.

**What this supersedes, and why.** D274 supersedes D145, which pinned cluster images by version
number and, until pins existed, forced `Always` on every image the controller config supplies. It
knowingly revives two things D145 rejected when it replaced the digest pinning designed as
D119/D120: `@sha256` references, and D120's control-plane→registry lookup. It differs from that
deploy-time design in four ways: it resolves at environment start, not at deploy; it falls back to
the recorded digest and then to the tag, never refusing; it covers only the configured registries;
and it applies to the environment facility alone. The reason is the facility's: an operator's new
dev image or toolchain should reach production at once, which a version pin promoted with the chart
cannot do. Keeping digests out of the controller config also spares each build the upgrade roll a
config change triggers ([upgrade-roll.md](../lifecycle/upgrade-roll.md)). What this leaves of D136's
version-pinning mitigation is [pod-internal-trust.md](../../../docs/platform/pod-internal-trust.md).
