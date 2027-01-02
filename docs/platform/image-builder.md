# The image builder

An env pod can carry an **image-builder sidecar** — a stock upstream kaniko container running the
worker's `kanikod` daemon — so an agent in the dev container can build a container image with
`kaniko --destination …` without a Docker daemon anywhere in the pod (D199). The builder mounts
nothing of the environment, so what it builds from is a build context the dev container **tars and
streams** to it.

## Two keys, both required

The switch has a deployment half and an environment half, and either alone composes no builder:

- **`controllerConfig.kaniko`** — the chart block carrying the builder's `image`, its `resources`
  and the executor flag list. Present ⇒ this deployment *can* build; absent ⇒ no environment gets a
  builder whatever its manifest says, and an environment that asked for one carries a `warning` on
  its issues channel naming the deployment as the half that cannot provide it
  ([issues-channel.md](../../controller/docs/state/issues-channel.md)) — the repo's file is right,
  so the entry does not send anyone to it.
- **`.kubecoder/config.yaml`'s `imageBuilder: true`** — the repo's opt-in. Present ⇒ this
  environment *does* build. The chart refuses to leave the block above out, so under it this is the
  whole switch.

That is the one difference from samba, whose chart block is the whole switch
([samba-work-share.md](samba-work-share.md)). It is per-environment because the builder is a **root**
container: an environment that never builds should not host one.

The builder is in **neither catalog** — it is not a toolchain and not a service, so it is absent from
`kc catalog`, cannot be selected through a manifest's `tools:`, and is not a `cexec` target. The
catalog is the menu of things a manifest may select, and the builder is not one of them.

An agent nevertheless learns the command exists two ways, both gated on the environment actually
having a builder: the per-env rendered `CLAUDE.md`, and `kc env describe`, which names the builder
under `tools & services` ([env-describe.md](../../worker/docs/env-describe.md)). Neither reads a
catalog `instructions` field, because there is no catalog entry to carry one — kc writes the rundown's
blurb itself. That the capability is taught this way rather than through D147's split is deliberate,
not drift.

## The builder sees nothing of the environment

Its mount set is exactly two volumes — the worker ImageVolume read-only (where `kanikod` comes from)
and the socket `emptyDir` it shares with the dev container. **There is no `/work` at any path**, no
home stack, no kubeconfig, no catalog secret, no shared `/tmp`, and no `env` list at all. Nothing of
the environment is in the builder's mount namespace, so no `RUN` step can reach the work dataset —
that is a structural property, not a convention a Dockerfile could break. The composed shape is
[sidecars.md](../../controller/docs/kubernetes/sidecars.md).

It runs as root because kaniko's executor unpacks image layers into its own root filesystem. That
root reaches its own container and nothing else; the pod-wide exposures every co-pod container shares
still apply ([pod-internal-trust.md](pod-internal-trust.md)).

## The context is streamed, not mounted

Because the builder has no `/work`, the `kaniko` client tars the context **in the dev container**,
where `/work` is at its true path, gzips it, and streams it over the exec transport's stdin
descriptor; the executor reads it as `tar://stdin` and unpacks it into a directory of its own. So
everything a Dockerfile reads must live under `--context`, and a `.dockerignore` is what keeps the
transfer small — the client filters the tar with the same file the build applies. Every build reports
what the transfer cost, which is what makes a fat context self-evident rather than mysteriously slow.
The two halves are [image-builder-client.md](../../worker/docs/image-builder-client.md) and
[image-builder-daemon.md](../../worker/docs/image-builder-daemon.md).

Three consequences the design accepts:

- **One build at a time.** kaniko is a one-build-per-process design that unpacks into a fixed
  directory, so the daemon serializes builds. A second caller waits, and the wait is bounded
  client-side.
- **A process does not outlive its build.** A server started in a `RUN` step would hold its port in the
  whole pod, so the daemon ends whatever a build leaves running
  ([image-builder-daemon.md](../../worker/docs/image-builder-daemon.md#ending-what-a-build-left-running-d313)).
- **No output-file flags.** `--tar-path` and the rest of the executor's output-file family write into
  the builder's own filesystem, which the dev container cannot read and the daemon deletes before the
  next build, so the client refuses them rather than passing them through.

## Restarting on a chart change

All three of the block's keys are read once, at container start: the image by the kubelet, the
executor flags and the resource limits off the daemon's own command line and container spec. So
raising `kaniko.resources.limits.memory` because builds OOM-kill, or adding an executor flag,
reaches a running environment only when its pod is next recreated — a
[restart](../../controller/docs/lifecycle/restart.md), a Stop and a Start, or the deploy's own
[upgrade roll](../../controller/docs/lifecycle/upgrade-roll.md).
