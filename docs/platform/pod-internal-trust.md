# Pod-internal trust model

An env pod runs the dev container beside whatever sidecars the manifest and config select — catalog
**service** sidecars, **tool**/**toolchain** sidecars, an optional **image-builder** sidecar, an
optional **Samba** sidecar — plus init containers, all sharing one network namespace and one PID
namespace. This is who inside that pod is trusted with what, who reaches the env's web editor, and
why the three residuals that leaves are accepted rather than closed (D136).

## The premise: single-operator trust

Manifests are operator-authored and every image is operator-chosen, so the threat model has **no
attacker inside the pod**. The boundary the composition draws is about **blast radius** — how far a
compromised *third-party* image can reach — not about defending KubeCoder against the operator's own
repo. Read every "withheld from" below as bounding a supply-chain compromise, not as sandboxing a
hostile tenant.

## Who holds what

The composer hands each container only what it needs, so the crown jewels concentrate in the dev
container:

| Container | `KUBECODER_*` tokens | catalog secrets | shared home | `/work` | SSH host key |
| --- | :---: | :---: | :---: | :---: | :---: |
| dev | ✓ | the manifest's, the deployment-wide ones, plus `GH_TOKEN` | ✓ | ✓ | ✓ |
| tool / toolchain sidecar | ✓ | the manifest's `secretFiles`, as files | ✓ | ✓ | — |
| catalog service sidecar | — | its own entry's `secrets:` | — | its entry's `mountWork` | — |
| image-builder sidecar | — | — | — | — | — |
| Samba sidecar | — | — | — | ✓ | — |
| init containers | — | — | — | — | — |

The **SSH host key** column is the sshd capability's material — the private key, its certificate,
`sshd_config` and `authorized_keys`. It rides a `medium: Memory` emptyDir mounted on the dev
container and on nothing else, deliberately not the node-backed `/run/kubecoder` every parity
sidecar mounts read-only ([mounts.md](../../controller/docs/kubernetes/mounts.md)), so the key
reaches neither node disk nor a third-party image's mount namespace.

- **No container holds a Kubernetes credential at all.** Automount is off pod-wide and nothing
  projects a ServiceAccount token by any other route, because nothing in the pod calls the API
  server: `cexec` reaches a sibling over a unix socket
  ([exec-socket.md](../../worker/docs/exec-socket.md)), and the worker daemon, `kc` and the VS Code
  extension never touch it. The pod runs under the namespace default ServiceAccount and there is no
  per-env grant to escalate to.
- **The `KUBECODER_*` control and env tokens** reach the dev container and every tool/toolchain
  sidecar, kubelet-set so nothing in a container can spoof them
  ([pod-env.md](../../controller/docs/kubernetes/pod-env.md#the-kubecoder_-platform-block-on-tool-sidecars-d181)).
  Service, image-builder, Samba and init containers receive none, and `cexec` forwards none either —
  its env mirror drops the whole `KUBECODER_` prefix
  ([cexec-env-mirror.md](../../worker/docs/cexec-env-mirror.md)). A service sidecar carries
  `KUBECODER_ENVIRONMENT_ID` alone — the environment's id, an identifier rather than a credential —
  and a catalog entry may declare no other `KUBECODER_` name (D289,
  [sidecars.md](../../controller/docs/kubernetes/sidecars.md#a-service-may-mount-work-and-every-service-learns-its-env-id-d289)).
- **The `fleetAdmin` pair** — the adapter endpoint and its bearer — reaches the **dev container**
  and no sidecar, even though every tool sidecar carries the `KUBECODER_` block above: Claude runs
  nowhere else. The endpoint alone also reaches the policy-render init, which writes it into the
  registration ([fleet-admin.md](fleet-admin.md)).
- **The manifest `secrets`, the deployment-wide `controllerConfig.secrets` and `GH_TOKEN`** reach
  the dev container only. The keys a manifest lists under `secretFiles` are the exception: read-only
  files under `/run/secrets` on the dev container **and** every tool/toolchain sidecar, where a tool
  run through `cexec` reads them
  ([secrets-and-kubeconfig.md](../../controller/docs/kubernetes/secrets-and-kubeconfig.md#secret-files-d279)).
  A **catalog service
  sidecar** holds a different set: whatever its own catalog entry declares under `secrets:` (D196,
  [catalogs.md](../../controller/docs/config/catalogs.md)), projected by `secretKeyRef` from the same
  catalog Secret. That declaration is the operator's, in the chart, and is **not** gated on the
  selecting environment's `capabilities` — so a service entry naming `github-rw` hands its sidecar a
  GitHub write token in an environment whose own `capabilities.github` is `none`. What bounds it is
  the operator's curation of the catalog, and the fact that a service sidecar holds no token and no
  shared home. The Samba sidecar carries its own dedicated single-key SMB credential
  and nothing else.
- **The shared home and `/work`** go to the dev container and the tool/toolchain sidecars, because a
  `cexec` into a tool sidecar is meant to look like the dev box (D117). Samba takes `/work` without
  the home, as root. A catalog service sidecar mounts no home, and `/work` only where its catalog
  entry sets `mountWork` — the operator's call, as its `secrets:` are — beside its own data volume.
  A flagged service reads and writes every checkout, so its image's blast radius takes in the whole
  source tree; one left unflagged sees none of it. A project's shared-repo clones ride the `/work`
  column wherever it is ticked or flagged
  ([mounts.md](../../controller/docs/kubernetes/mounts.md)).
- **The image-builder sidecar holds none of it, `/work` included.** Its whole mount set is the worker
  ImageVolume and its own socket `emptyDir`, so the work dataset is not in its mount namespace at any
  path and a build reads only the context the dev container streamed to it
  ([image-builder.md](image-builder.md)). It is root, and that root reaches nothing of the
  environment.

## What every co-pod container is trusted with anyway

Two things are shared pod-wide and deliberately so, and they are what make the withholding above
**defense-in-depth rather than a hard wall**:

- **One network namespace.** A `127.0.0.1` bind is therefore *pod*-scoped, not *container*-scoped: the
  worker's unauthenticated session (`:44556`) and MCP (`:44557`) listeners are reachable from
  **every** co-pod container. What the loopback bind buys is exclusion of **off-pod** callers — the
  same request against the pod IP is a 404 (D071/D074); what it does not buy is isolation of the dev
  container from its sidecars. The **sshd** listener on `44522` is the deliberate exception to the
  bind rule rather than to the trust rule: it binds the pod IP and the env Service publishes it on
  port 22, so it is reachable off-pod — and it authenticates its caller
  ([ssh-transport.md](ssh-transport.md)). The web editor's gate on `44558` listens on the pod IP too
  and checks a token ([below](#the-web-editor)). So do the worker's HTTPS ports, and they check
  nobody: each passes what comes in on to one port that the repository declares for it, in the place
  of that port itself ([the https capability](../../worker/docs/capabilities/https.md)). They connect
  over loopback, which would open the two loopback listeners to the network if a repository could
  declare their numbers, and the manifest model refuses those
  ([manifest-validation.md](../../packages/kubecoder-contracts/docs/manifest-validation.md#kubecoders-own-ports)).
  Neither loopback surface hands back a projected secret — the session routes return session and cwd
  data, the MCP tools answer with fixed status strings — but a co-pod caller can drive session
  lifecycle, claim tmux clients as VS Code viewers (which decides whether the phantom-attach reaper
  may detach them, and holds the environment in use for as long as it keeps reporting), forge a
  turn-boundary poke that costs the controller a `/status` pull, forge notification forwards, and
  queue a resume nudge onto a session's registry row
  ([localhost-subpath.md](../../worker/docs/api/localhost-subpath.md),
  [mcp-server.md](../../worker/docs/api/mcp-server.md)).

  The nudge is the only MCP call that **writes**, so its bound is what the argument rests on. The
  tool names no session: it reads its caller's identity off a header on the tool-call request, which
  over an unauthenticated bind is an assertion rather than a credential, so a co-pod caller chooses
  which session the write lands on. What that pick buys is one boolean on a row the registry already
  tracks — an unknown name is refused rather than appended, the wording a nudge ships is a
  worker-side constant no call supplies, and the next boot restore consumes it on a row it would have
  resumed regardless. The reach is which prompt a session wakes on, not whether it runs.
- **One PID namespace** (`shareProcessNamespace`, D117), kept because tool-container parity rests on
  it. Every container can see, signal and read `/proc/<pid>/environ` of every other container's
  processes.
- **A mounted exec socket is a grant.** A tool sidecar's exec daemon accepts any connection that can
  open its socket — no peer-credential check, no token, no uid gate — so mounting the volume the
  socket lives on *is* the authorization. A parity sidecar's socket sits in the shared
  `/run/user/<uid>` scratch, so every parity sidecar can drive every other one's daemon, not just the
  dev container. The image builder's socket is on a dedicated volume the dev container alone also
  mounts, and its daemon serves one thing — the kaniko executor, whatever the request said — so the
  grant it hands out is "run a build" rather than a root shell
  ([image-builder-daemon.md](../../worker/docs/image-builder-daemon.md)).

## The web editor

The env's web editor, `code serve-web`, runs with VS Code's own connection token off (D310,
[the editor capability](../../worker/docs/capabilities/editor.md)), so whoever reaches it unchecked
gets a terminal as the environment's user, in the dev container, under the worker's own environment —
every secret of the dev container's row above included. There are three ways to it:

- **The gate**, on `44558` of the pod's address, admits only the environment's editor token. The pod
  IP is reachable from every co-pod container and from every pod in the cluster, and the env Service
  publishes no port onto the gate, so the token is the whole lock there. It reaches a caller through
  the controller's operator-only route, which refuses the env's own self-action token
  ([controller-api.md](../api/controller-api.md#get-environmentsenvideditortoken--the-editors-token)).
- **The sockets**, with no token: `/run/kubecoder/editor.sock`, and the `/tmp/code-<uuid>` socket of
  the server a first request starts. `/run/kubecoder` is mounted on the dev container and, read-only,
  on every tool and toolchain sidecar, and a read-only mount still lets a process connect to a socket
  in it; the shared `/tmp` reaches the same containers
  ([mounts.md](../../controller/docs/kubernetes/mounts.md)).
- **The token file**, `~/.vscode-cli-data/kubecoder-editor-token`, `0600` in a per-env home overlay
  every tool and toolchain sidecar mounts with the rest of the home stack.

The sockets and the token file reach exactly the containers that already hold the environment's
home, `/work` and `KUBECODER_*` tokens. A catalog service sidecar, the image builder and Samba mount none of
`/run/kubecoder`, the shared `/tmp` or the home, which is why the editor listens on a socket there:
on a loopback port the shared network namespace would hand each of them the tokenless editor.

## The three accepted residuals

Under the single-operator model these are documented rather than fixed:

1. **`/proc/<pid>/environ`.** A compromised **root** service sidecar can read the dev container's
   process environment through the shared PID namespace and recover its secret env vars — `GH_TOKEN`,
   the control token, the manifest's and the deployment's catalog `secrets`, and in a `fleetAdmin`
   environment the MCP adapter's
   shared bearer, whose reach is the whole fleet rather than this environment
   ([fleet-admin.md](fleet-admin.md)). It runs in both directions: a service sidecar's own
   declared catalog secrets are env vars too, so any compromised co-pod container reaches them the
   same way, and the withholding in the table above buys blast-radius reduction rather than
   confinement. The same holds for a `cexec`'d command's own process
   for its lifetime: the mirrored environment reaches it natively, so it is in that process's
   `environ` — but never on its argv or in the world-readable `/proc/<pid>/cmdline`
   ([exec-socket.md](../../worker/docs/exec-socket.md)). Removing the shared PID namespace would cost
   tool-container parity its likeness; moving every secret out of env vars is a redesign this model
   does not attempt.
2. **Co-pod-reachable loopback surfaces.** The two unauthenticated listeners trust every co-pod
   container by construction. This stays a documentation boundary: no per-pod auth, token or uid is
   written on either surface.
3. **A LAN-reachable shell into the dev container.** Where the deployment enables the SSH transport,
   anything that can reach the env's address can attempt a login, and a successful one *is* the dev
   container's own user — every token in the table above included. What bounds it is key curation
   and the network, nothing else, and both are the operator's
   ([ssh-transport.md](ssh-transport.md)). Unlike the two above this is not a supply-chain scenario:
   it is a door the deployment opens on purpose, and the residual is that its only lock is the
   deployment-wide `authorizedKeys` list.

The first two are supply-chain scenarios against operator-chosen images, and the mitigation D136
leaned on — **version-pinning the catalog service images**, so an operator-chosen image is not
silently replaced — **does not hold as a whole**. How far it holds follows each image's pull posture
([pod-composition.md](../../controller/docs/kubernetes/pod-composition.md), D274); *root* marks a
container running as uid 0:

- **Floating upstream services do not hold it.** `postgres:18` (root),
  `opensearchproject/opensearch:2`, `rabbitmq:4.3-management` (root) and `rustfs/rustfs:latest`
  declare `imagePullPolicy: Always`, so a re-pushed tag reaches the next start. Residual 1 stays open
  through the two root ones.
- **A version-pinned upstream image holds it.** The image builder's kaniko (root), on a versioned
  debug tag, carries no policy and pulls `IfNotPresent`.
- **The facility images on a configured digest registry do not hold it, by design.** The dev
  container and the two inits that run its image, the toolchains, a catalog service whose image is
  the operator's own, and the local-home volume are composed by digest at each start: a running pod
  keeps the digest it started on, and the next start takes the operator's newest build.
- **The worker and vsix volumes and the Samba sidecar (root) hold it.** They are Build-Main pins,
  moved only by a Build-Main or a promotion.
- **Author-supplied inline tool images are outside it**: they are composed as their author wrote
  them.

The residuals stand either way: the shared PID namespace (D117) and the loopback surfaces are
properties of the composed pod, not of how fresh an image is.

## A sandboxed headless session's box

A headless session created with a write scope — `sandbox`, `sandboxWritableDirs`,
`sandboxReadOnlyCwd` — runs its `claude`, and every `cexec` that `claude` issues, with every mount
outside the scope read-only, enforced by the kernel in a user and mount namespace the worker builds
([sandbox.md](../../worker/docs/sandbox.md), [worker-api.md](../api/worker-api.md)); `disableFleetAdmin` takes the fleet tools and their bearer
away from a session ([fleet-admin.md](fleet-admin.md)). The box sits **inside** the premise above,
not against it: it keeps an agent driven unattended from stumbling into writing where it should
not, or into the fleet, and is no wall against a process that sets out to leave. It adds no network
and no PID namespace, so what this page calls shared pod-wide stays reachable from inside it, and
these are its known ways out:

- **A hand-made exec request without the scope.** The scope reaches a tool sidecar as a field of the
  request `cexec` builds, and a mounted exec socket is a grant (above): a request a boxed process
  writes to the socket itself, leaving the field out, runs unboxed in the sidecar.
- **Another same-uid process's `/proc/<pid>/root` and `/proc/<pid>/environ`.** The shared PID
  namespace leaves every unboxed process in the pod visible to a boxed one of the same uid:
  `/proc/<pid>/root` opens that process's mount namespace, writable mounts and all, and
  `/proc/<pid>/environ` its environment — the fleet bearer a `disableFleetAdmin` session was spawned
  without included.
- **The fleet tools on its own environment.** A session that keeps the `fleetAdmin` tools reaches
  its own environment through the controller, and what it asks for there — a file written, a
  session started, a project entry point run — happens unboxed. `disableFleetAdmin` closes this one.
- **Timers.** A timer's prompt runs as a new headless session and a timer carries no sandbox field,
  so a boxed session that creates one — `kc timer create`, or the fleet tool — schedules unboxed
  work.
- **Nested sessions.** A session started from inside a boxed one — `kc session create-headless`, or
  the fleet tool — is a new context, boxed only if its own create asks for it.
- **The unauthenticated loopback surfaces.** The worker's session and MCP listeners answer a boxed
  caller like any co-pod one, so it can drive any session in the environment and start an unboxed
  one.
- **The web editor.** Its socket under `/run/kubecoder` and its token file in the home are both in a
  boxed process's reach, and the box adds no network namespace, so the gate is too. A terminal the
  editor opens runs unboxed ([above](#the-web-editor)).
- **What the scope keeps writable.** `$HOME` and `/tmp` are writable roots in every box, and
  unboxed processes read the same home: a file a boxed session leaves there that an unboxed one
  later loads or runs — a shell profile, a Claude settings file — acts unboxed.

## Not covered here

The Samba
sidecar's own root plus shared-PID exposure and its LAN-narrow mitigation are
[samba-work-share.md](samba-work-share.md). The system-level directional rules — which component may
dial which — are [topology.md](../architecture/topology.md).
