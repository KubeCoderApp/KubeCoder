# Sidecars and init ordering

Every container in an env pod other than the dev container is composed as an **init container**:
either a native sidecar (`restartPolicy: Always`, started before the pod is Ready and kept running)
or a run-to-completion init. This doc covers what each kind is built from and the order they are
emitted in. The dev container is [pod-composition.md](pod-composition.md); the mounts they share are
[mounts.md](mounts.md) and [home-and-overlays.md](home-and-overlays.md).

## Init order

The composer appends in exactly this sequence, and the pod spec preserves it:

1. **Service sidecars**, one per manifest `services` entry, in manifest order.
2. **Tool sidecars**, one per composed `tools` entry, in declaration order.
3. **The samba sidecar**, when `controllerConfig.samba` is set.
4. **The image-builder sidecar**, when the environment composes one.
5. **The policy-render init**, which writes the managed policy
   ([home-and-overlays.md](home-and-overlays.md)).
6. **The home-seed init**, always last.

Only the tail carries meaning: the last two are run-to-completion, so keeping them there means every
sidecar has already Started when the policy is written and the pod's dotfiles are settled.
Everything before them is a native sidecar, and k8s holds each init container until the preceding
one reports Started.

## Service sidecars are raw container YAML (D029)

A catalog `ServiceConfig.container` is a raw Kubernetes container spec. The composer copies it,
defaults `name` to the catalog key, sets `restartPolicy: Always`, and composes onto it only what it
owns ([catalogs.md](../config/catalogs.md)) and what the manifest entry asks:

- **mounts**, after any `volumeMounts` the catalog spec declares: `/work` read-write and each shared
  repo's overmount inside it when the entry sets `mountWork` (D289, below), then the data mount when
  the entry declares a `dataPath` ([mounts.md](mounts.md));
- **env**: `KUBECODER_ENVIRONMENT_ID` first, then the container's authored `env`, then one
  `secretKeyRef` env var per entry in the catalog entry's own `secrets` map (D196) — so authoring
  order is preserved;
- **resources**, where the manifest entry is a `{use:}` selector that sets its own: laid over the
  catalog's, `limits` and `requests` merged key by key and any other key replaced, into a new dict —
  the catalog's block is shared by every env and is never written to. An entry that sets none — a
  bare name always — keeps the catalog's block.

A service sidecar gets **none** of the tool parity below but the `/work` mount `mountWork` adds — no
home stack, no `HOME`, no token and no other member of the `KUBECODER_*` block, no `envFrom`, no
shared `/tmp` or `/run/user`, no `.local`, no `/dev/shm`, no `/run/kubecoder`, and no exec daemon,
so it keeps its own image's command and is **not** a `cexec` target. It runs a real workload rather
than idling, so hosting the daemon would mean supervising that workload rather than being it;
`kubectl exec` from outside is how one is debugged. What still reaches it is what the pod spec sets
pod-wide — `shareProcessNamespace`, and the env uid unless the entry's own `securityContext`
overrides it ([pod-composition.md](pod-composition.md)).

### A service may mount `/work`, and every service learns its env id (D289)

`mountWork` (default `false`) gives a service the environment's checkouts: the sidecar mounts the
`work` volume at `/work` read-write, then `_shared_repo_mounts` overmounts each shared clone inside
it — the samba sidecar's `/work`-only shape, and nothing else of tool parity. A service that works
on the source tree on its environment's behalf, a sync daemon say, needs that tree; the operator,
who curates the catalog, says which service may reach it. A raw catalog spec could already name the
pod's `work` volume and the composer would copy it, but that volume name is internal, not a
contract: nothing refuses it, and `mountWork` is the supported way. A toolchain has no such key —
every tool sidecar mounts `/work` unconditionally, and a switch there could only break `cexec`,
which runs in the caller's working directory under `/work`. What a flagged service writes there is
owned by the pod-level uid, the dev user, unless the entry sets a `securityContext` user of its own.

Every service sidecar, flagged or not, carries `KUBECODER_ENVIRONMENT_ID` as a plain value, so a
service can name the environment it serves. It is the one platform variable a service holds — no
control or self-action token, nothing else of the block — and no catalog entry can replace it or add
another: a `KUBECODER_` name in a service's `container.env` or `secrets` refuses controller startup
([config-model.md](../config/config-model.md)). `GET /catalog` says which services mount `/work`
(`CatalogServiceView.mountWork`), and `kc catalog` prints a row for each that does.

## Tool sidecars come from two authoring forms (D078/D115)

A manifest `tools` entry is either an inline `ManifestTool` or a `{use: <name>}` **toolchain
selector**, and both compose to a native sidecar named by the tool's **effective** name — an inline
tool's `name`, a selector's `use`. Every walk over tools uses that effective name: the reserved-name
check, the Service ports, the activation map, the instruction sections.

- An **inline tool** is built from the typed contract model: image, resources, and `workingDir` only
  when present. Its required `resources.limits.memory` is enforced at the contract layer, so it
  passes through verbatim.
- A **selected toolchain** composes like a service sidecar — copy the catalog's raw `container` dict,
  overwrite `name`, lay a selector's own `resources` over the catalog's the same way, set
  `restartPolicy: Always`.

Both forms carry the deployment's sandbox AppArmor profile where it names one, merged into any
`securityContext` a toolchain authored
([pod-composition.md](pod-composition.md#the-sandbox-apparmor-profile-is-stamped-over-an-authored-one-d294)).

**Neither form authors the container command.** It is the controller's, in both: the exec daemon
bound to that container's own socket, which is at once what makes the container reachable by `cexec`
and what holds it open ([exec-socket.md](../../../worker/docs/exec-socket.md)). There is no
keep-alive concept — no `command`/`args`/`tty` on the inline tool schema, and a catalog toolchain
declaring `command` or `args` refuses controller startup, since a declared one would fight the
composed daemon argv ([catalogs.md](../config/catalogs.md)).

A toolchain's `expose` ports reach the env Service as `<toolchain>-<port>`, exactly as a service's
do. The composer rejects a tool name that collides with a controller-emitted container name (the
profile's dev-container name, `policy-render`, `home-seed`, `samba` when configured, and `kaniko` in
an environment that composes the image builder — each reserved only when it is actually emitted, so
the same tool name still composes where nothing emits that container), and rejects colliding
emitted Service port names, which the manifest schema cannot see because it does not know about the
`tcp/udp` split or the `<service>-<port>` naming.

A selector naming a toolchain **absent from the catalog refuses the composition** rather than being
composed around, ahead of both refusals above and of the overlay and port checks the entry would
otherwise reach ([manifest-guards.md](../lifecycle/manifest-guards.md)). So every walk over `tools`
below reads the manifest's own entries and each one resolves.

## Tool-container parity (D117)

A tool sidecar is composed to *look like* the dev container, so a `cexec <tool>` — or a bare `kubectl
exec` — resolves the same identity, `HOME`, home contents and runtime-socket namespace, differing
only by which binaries the image ships. Both authoring forms compose the same stack through one
shared helper, so parity cannot drift between them:

- **The worker ship ImageVolume, read-only at the same `/opt/kubecoder/bin`** the dev container
  mounts it at (D121, [worker-delivery.md](worker-delivery.md)) — that is where the exec daemon this
  sidecar runs as its container command comes from, so the mount and the composed argv have to agree
  or the container cannot start. The vsix ImageVolume is **not** part of parity: it is
  dev-container-only, since no sidecar runs the tunnel that installs the extension. Neither is the
  sshd volume, and there the exclusion is load-bearing rather than merely unnecessary — it holds the
  env's SSH host private key, so no third-party image's mount namespace may see it
  ([mounts.md](mounts.md)).
- **The env ConfigMap at the same `/etc/kubecoder`** ([env-configmap.md](env-configmap.md)) — so
  `env.json` and the per-tool activation map are readable from inside a sidecar, which is what a
  `cexec` issued *there* resolves its target against. Neither pointer variable is projected onto a
  sidecar's env: the worker falls back to the `/etc/kubecoder` paths when they are unset
  ([pod-env.md](pod-env.md)).
- **The full home stack** — the shared `home` base, the `.local` ImageVolume, the per-pod `.kube`
  `emptyDir`, every per-env persistent overlay, and the read-only per-file kubeconfig projections
  that land inside `.kube` ([home-and-overlays.md](home-and-overlays.md)). One helper builds it for
  both roles, so the tool's home equals the dev container's by construction — including the `~/.kube`
  file set, which a `cexec` sees byte-identical. The kubeconfig files are still projected by
  reference from the catalog Secret, so a second read-only consumer changes nothing about the projection
  posture ([secrets-and-kubeconfig.md](secrets-and-kubeconfig.md)).
- **`/work` plus each shared repo's `/work/<path>` overmount, and `/run/kubecoder` read-only** — the
  same volumes the dev container mounts, so a shared checkout resolves in a tool prompt rather than
  reading as an empty directory, the env-name file is readable there, and a rename of a running env
  is live in-tool with no extra machinery ([mounts.md](mounts.md)). Read `/run/kubecoder` exactly:
  the sshd volume's `/run/kubecoder-sshd` is a different volume and is **not** here.
- **The `secretFiles` directory, read-only at `/run/secrets`**, when the manifest lists any key —
  the dev container's own volume, so a tool reads a secret file at the path the mirrored environment
  names ([secrets-and-kubeconfig.md](secrets-and-kubeconfig.md#secret-files-d279)).
- **`HOME` plus the `KUBECODER_*` platform block**, merged over the tool's declared env
  ([pod-env.md](pod-env.md), D181).
- **Shared `/tmp` and `/run/user/<uid>`** ([mounts.md](mounts.md)) — which is also where this
  sidecar's exec socket lives, so the client reaches it with no volume of its own.
- **An oversized `/dev/shm`** when the tool or toolchain declares `shmSize`: that sidecar alone
  mounts a `medium: Memory` `emptyDir` with the declared `sizeLimit`, since Chromium and Playwright
  outgrow the kubelet's 64 MB default. Never shared with the dev container; unset leaves the default.

The pod's `shareProcessNamespace` completes the likeness ([pod-composition.md](pod-composition.md)).
The dev-container-exclusive mounts are deliberately not here.

## The samba sidecar

`_samba_sidecar` composes a native sidecar named `samba` when `controllerConfig.samba` is present. It
runs as **root** (`runAsUser: 0`, overriding the pod-level env uid), exposes 445, projects its
dedicated single-key credential Secret by reference through `envFrom`, and mounts **only** `/work`
read-write, each shared repo's overmount inside it, and the chart ConfigMap's two `subPath` files —
no home stack, no kubeconfig, no catalog secret, no shared `/tmp`, no `state`/`worker`/`env-config`,
and no `env` list at all. That `/work`-only isolation is what structurally confines an `smbd`
compromise; the overmounts widen the share to what `/work` already means everywhere else, not to a
new tier ([mounts.md](mounts.md)). Its `resources` come straight from config, limits-only, and the
pod-wide zeroing pass books its memory request at 0 like every other composed container
([pod-composition.md](pod-composition.md)).

The feature — what the share is for, its wire capability bit, and the operator-facing posture — is
[samba-work-share.md](../../../docs/platform/samba-work-share.md) (D139); the `SambaConfig` block and
its startup memory guard are [config-model.md](../config/config-model.md).

## The image-builder sidecar

`_image_builder_sidecar` composes a native sidecar named `kaniko` when — and only when — the chart's
`controllerConfig.kaniko` block is present **and** the manifest sets `imageBuilder: true`. That
two-key gate is a single method every image-builder site reads (the sidecar, the socket volume, the
dev-container mount and env var, the reserved name, the worker's guidance flag), so no site can
answer "is there a builder" differently from another. The feature is
[image-builder.md](../../../docs/platform/image-builder.md) (D199).

Its container dict is built **from scratch** — the block carries no raw container spec — so what it
holds is the whole of it:

- **Root** (`runAsUser: 0`, overriding the pod-level env uid): kaniko's executor unpacks image layers
  into its own root filesystem.
- **No declared `imagePullPolicy`**: the block carries no container spec to declare one, so the tag
  decides. On a configured digest registry the image is composed by digest, or as written with the
  fallback's `Always` when no digest is known ([pod-composition.md](pod-composition.md), D274).
- **The command is the build daemon**, `/kubecoderenvtools/bin/kanikod <socket>` with the block's
  `executorFlags` appended — the same `<binary> <socket>` head every exec daemon takes, since both
  daemons read the socket path as `argv[1]`.
- **Exactly two mounts**, and the absence of everything else is the requirement rather than an
  omission: the worker ship ImageVolume read-only at `/kubecoderenvtools/bin`, which is where
  `kanikod` comes from, and its own socket `emptyDir` at `/kubecoderenvtools/var`. **No `/work` at
  any path**, no shared-repo overmount, no home stack, no `HOME` or `KUBECODER_*` block — no `env`
  list at all — no `/run/kubecoder`, no shared `/tmp` or `/run/user`, no kubeconfig, no catalog
  secret, no `/dev/shm`. Nothing of the environment is in this container's mount namespace.
- **`workingDir` pinned to the socket mount**, and that is not cosmetic: unpinned, the daemon
  inherits the kaniko image's own WORKDIR on the ephemeral root filesystem, which the executor's
  `--cleanup` deletes between builds — after which every later spawn fails. A mount path survives
  that pass, because kaniko ignore-lists every path it reads out of `/proc/self/mountinfo`.
  `/kaniko` would survive too and is deliberately not used: kaniko writes its own `Dockerfile` there
  on every build.
- **`resources` straight from config**, limits-only; the pod-wide zeroing pass books its memory
  request at 0 like every other composed container ([pod-composition.md](pod-composition.md)), and
  `limits.memory` presence is a startup guard on samba's clause
  ([config-model.md](../config/config-model.md)).

The socket `emptyDir` is the one volume shared with the dev container, which mounts it at an ordinary
`/run` literal of its own ([mounts.md](mounts.md)) and finds the path in a projected env var
([pod-env.md](pod-env.md)) — the `/kubecoderenvtools` prefix stays gated to the builder. The volume
reaches those two containers and nothing else.

The builder is **not** a `cexec` target: it is neither an inline tool nor a selected toolchain, so it
gets no entry in the activation map and `cexec` refuses it before it dials anything. The only client
of its daemon is the dev container's `kaniko` command
([image-builder-client.md](../../../worker/docs/image-builder-client.md)).
