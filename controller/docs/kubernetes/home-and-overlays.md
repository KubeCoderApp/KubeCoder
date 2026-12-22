# The home stack as mounted into the pod

One shared ZFS home is mounted at `/home/<user>` on every env pod (D061) and three overlay tiers are
layered over it (D096). This doc is the **mount** composition — which volume backs which tier, how
the overlay list is derived and validated, and what seeds into the home. The same tiers as an
**on-disk** layout, and the chowning that provisions them, are
[storage-and-metadata.md](../state/storage-and-metadata.md); why the home is shared at all is
[shared-home.md](../../../docs/platform/shared-home.md). Every tool sidecar mounts this identical
stack ([sidecars.md](sidecars.md), D117), so the composition below is consumed twice from one helper.

## The three tiers

- **Shared** — the ZFS home itself, one hostPath volume named `home` mounted at `$HOME`. Anything not
  overlaid resolves here: `~/.claude`, `~/.claude.json`, `.vscode-cli-shared`,
  `.vscode-server-shared` and the git identity and credentials, all shared across envs by intent.
- **Per-pod** — two dirs, neither ever seeded, neither reaching the shared home. `.local` is a
  Kubernetes **ImageVolume** mounting the local-home image's root at `$HOME/.local` with no `subPath`
  (D075), so the kubelet distributes it; `.local/bin/claude` lives there, and nothing is written
  back. `.kube` is a plain `emptyDir` (`HOME_OVERLAY_DIRS`), created fresh on every pod start —
  [below](#kube-is-fresh-every-start-so-the-kubeconfigs-land-in-a-clean-dir).
- **Per-env persistent** — one hostPath volume per overlay dir, backed by `home/<dir>` under the
  env's nested storage root ([mounts.md](mounts.md)) and mounted at `$HOME/<dir>`. Each starts empty
  — never image-seeded — and survives a restart or a stop→start. The mountpoint it lands on is a
  directory *in the shared home*, which the controller creates and owns ahead of the pod so the
  kubelet never materialises it `root:root` for every other env to meet
  ([shared-home-provisioning.md](../state/shared-home-provisioning.md)).

An overlay **masks** whatever the image baked at that path, so a dir that is overlaid must not also
be a dir the image ships content in.

A running pod cannot take on an overlay it was not composed with, so adding or removing a
`homeOverlays` entry — the profile's, the manifest's own or one a selected toolchain brings —
reaches an environment only through a [restart](../lifecycle/restart.md). A reset takes the backing dirs with
the rest of the env folder
([storage-and-metadata.md](../state/storage-and-metadata.md)), so the overlays come back empty.

## `.kube` is fresh every start, so the kubeconfigs land in a clean dir

`_home_stack_mounts` emits the `.kube` `emptyDir` **ahead of** the per-file kubeconfig `subPath`
projections ([secrets-and-kubeconfig.md](secrets-and-kubeconfig.md)), and the kubelet mounts in
declaration order — so those files land inside a directory that was created with the pod. The file
set in `~/.kube` therefore equals the projected set on every start.

Landing them straight on the shared home is what that replaces: a `subPath` mount makes the kubelet
create its mountpoint, and the mountpoint it leaves behind is a **root-owned zero-byte file** the
non-root pod cannot remove. On a fleet-shared home those stubs accumulate, so an env whose grant was
never on still showed the file it was never granted — an empty one, but present, and present is
what a reader checks. The projection logic itself is symmetric and grant-gated; only the directory
it wrote into was durable.

Being per-pod carries two more properties. Nothing written under `~/.kube` survives a restart or
reaches the shared home, so one env's kubeconfig work is never another's. And the dir is writable by
the env uid under the pod's `fsGroup`, which is what makes `kubectl`'s discovery cache work — on the
shared home it was root-owned and unwritable.

## Which dirs are persistent (D096/D115/D308)

`persistent_overlay_dirs` derives the list from four sources, appending each entry only if its exact
dirname is not already present, in the order **system → profile → manifest → toolchain**:

1. the controller's system list — `.vscode-cli-servers`, `.vscode-server`,
   `.vscode-remote-containers`, `.vscode-cli-data`;
2. the `homeOverlays` of the profile the pod composes with — the manifest's `profile`, or the
   deployment's default, which is also what a recovery pod takes
   ([config-model.md](../config/config-model.md#profiles-and-the-dev-container-d030));
3. `manifest.homeOverlays`;
4. the `homeOverlays` of every toolchain that is both selected by the manifest and present in the
   catalog, in selector-declaration order (D115).

**Each list belongs to whoever ships what writes the dir (D308).** The system list holds only
KubeCoder's own VS Code state: the three server trees, and the CLI data dir below. A dir the
dev image's own tools write is the profile's to declare, since the profile names that image, so the
deployment that picks the image decides what of its state is per-env. A tool-specific cache belongs to
the toolchain that owns the tool and is declared on that catalog entry, so a repo need not know what a
toolchain requires ([catalogs.md](../config/catalogs.md)). There is no inheritance between catalog
entries: an image built from another toolchain's image declares the same overlays again.

`.vscode-cli-data` earns its system slot: it holds the VS Code CLI's `code_tunnel.json` tunnel
identity, so persisting it per env means the identity survives the pod, and rooting it at the per-env
storage root keeps two concurrent envs on distinct tunnel ids (D088). The web editor keeps its server
releases (`serve-web/`) and the environment's editor token in it too, so the token survives a stop
and a Reset makes a new one ([the editor capability](../../../worker/docs/capabilities/editor.md)).

This one helper is the source of truth for **both** the pod's volumes and mounts and the host-side
`mkdir` + `chown` in `storage.ensure_env`, so the dirs the pod mounts always equal the dirs storage
provisioned. It runs on the create path ahead of provisioning, so a selector naming no catalog
toolchain never gets its overlay dir created either.

## Rejections, and what is a silent dedup

Every check is on the **derived** volume name (`home-<dir stripped of its leading dots>`), because
that — not the authored string — becomes a Kubernetes object name, and a duplicate makes the pod
invalid. `validate_home_overlays` runs both inside `_pod` (so restart's validation seam, which
provisions nothing, surfaces a `422`) and in bring-up before `ensure_env` (so a rejected create
leaves no stray dir on disk); it raises `ManifestInvalid`, surfacing as a restart `422` or, at
bring-up, as [recovery mode](../lifecycle/recovery-mode.md).

An exact-dirname repeat across sources — including a verbatim system-list dir like
`.vscode-cli-data` — is a **silent dedup**, one volume each. The three rejections are: a
different-dotting collision, where two different dirnames derive one volume name (manifest `gradle`
plus toolchain `.gradle`, or manifest `cache` beside the profile's `.cache`), named with both
sources; a collision with a built-in tier, so `vscode-server`, `local` and `.kube` are refused while
the verbatim `.vscode-server` dedups; and a derived name that is not a valid DNS-1123 label of 63
characters or fewer. A selector naming no catalog toolchain reaches none of them: it is refused
first, on the name ([manifest-guards.md](../lifecycle/manifest-guards.md)).

Of the built-in dirs, the dedup covers the **system persistent list only**, which is what makes
`.kube` refusable in its own spelling: it is per-pod, not persistent, so the exact-dirname pass never
absolves it and it falls through to the tier collision. That is the point — deduping it would compose
a second mount at `$HOME/.kube`, an invalid pod.

**A profile's list is held to these rules at config load, alone.** One rule set, `home_overlay_problem`,
serves both seams: `validate_home_overlays` runs it at compose over an env's whole effective set, and
the startup guard `assert_profile_home_overlays` runs it over each profile's list with no manifest
or toolchain beside it, after the manifest's own single-component rule
([config-model.md](../config/config-model.md#startup-guards)). A profile entry no env on that profile
could compose therefore refuses the config instead of every env on the profile — and, on the default
profile, the recovery pod those refusals fall back to. What a profile entry can still meet at compose
is a manifest or toolchain entry colliding with it, which refuses that env alone; its recovery pod
composes with the default profile's overlays and none of the manifest's or toolchains', so it
composes.

## The home-seed init seeds three dotfiles, once if absent (D116)

Kubernetes cannot mount-overlay a single file, so the three shell dotfiles the dev image owns —
`.bash_logout`, `.bashrc`, `.profile` — are copied into the shared home by an init container instead.
It runs the dev image but mounts the shared home **aside** at `/shared-home` rather than over
`$HOME`, so the image's own originals are not shadowed, and copies each file **only when the shared
home does not already have it** — a user-edited dotfile is never clobbered. It runs as root so `cp
-a` can preserve times and ownership onto the mountpoint; the copied files keep the image's
ownership, which is the env uid. It is the last init container in the pod
([sidecars.md](sidecars.md)).

It seeds nothing else. **No home overlay is image-seeded**, so there is no overlay-copy step: the
persistent tier starts empty by design, the per-pod `.kube` `emptyDir` is meant to be empty, and
`.local` arrives as an ImageVolume rather than a copy.

**It also sets the shared `/tmp`'s sticky bit.** That mode can only come from a root container — the
env uid cannot `chmod` a root-owned mount root — and this init is the one the pod already runs, so
the bit costs no extra container on the cold-start path. The volume is staged aside at `/shared-tmp`
for the same reason the home is, leaving the init's own `/tmp` unshadowed, and the script `chmod
a+t`s that stage before it copies a dotfile. Why the bit is needed, and why `a+t` rather than a
literal mode, is [mounts.md](mounts.md).

## The managed policy renders outside the home, read-only to the agent (D137)

The environment's managed Claude policy lives in `/etc/claude-code`: the per-env preamble as
`CLAUDE.md`, at Claude Code's system-level memory path, and — the directory being Claude Code's
managed-settings scope too — the worker's hook registrations, the two hook scripts they run and, in
a `fleetAdmin` environment, the north adapter's MCP registration
([fleet-admin.md](../../../docs/platform/fleet-admin.md)); what each file holds is
[claude-launch.md](../../../worker/docs/setup/claude-launch.md). The directory is a per-pod
ephemeral `emptyDir`, outside `$HOME` and therefore not routed through the overlay machinery above:
a standalone `emptyDir` plus a fixed-literal mount, the same shape as the `/run/kubecoder` worker
scratch. Being per-pod and unshared is the point: the policy is per-env, so it can never leak between
environments or persist into the shared home.

**One init container writes it, and the dev container mounts it read-only.** The `policy-render`
init runs the worker's `renderpolicy` mode once per pod start, after every native sidecar and before
the dev container exists ([sidecars.md](sidecars.md)), and holds the volume's only writable mount.
The dev container — where Claude runs, and the only other container that mounts the volume — mounts
it read-only, so nothing a session does there can rewrite the policy it runs under. The closure is
the mount rather than the directory's owner or mode: a process in the dev container that gains root,
by whatever route its image offers, still meets a read-only file system. **No container that keeps
running may mount it writable**, a native sidecar included, because the pod shares one process
namespace and the env uid reaches a running container's filesystem through `/proc/<pid>/root`. That
is why the render is a regular init container: it has exited before the dev container starts.

The init runs the dev container's image, at the same digest and under the same declared pull policy
([pod-composition.md](pod-composition.md)), with `/opt/kubecoder/bin/renderpolicy` as its command and
no arguments. It runs as the pod-level env uid — no `securityContext` — and the pod's `fsGroup` makes
the emptyDir under root-owned `/etc` writable to it without an image change or a `chmod`. Its inputs
stop at the worker ImageVolume and the env ConfigMap at `/etc/kubecoder`, both read-only, the policy
volume itself, `KUBECODER_MANUAL_URL` and, with fleet reach, `KUBECODER_MCP_URL` — the adapter's
endpoint, never its bearer: no home, no `/work`, no Secret. A failed render does not hold the pod in
its init phase. The mode exits 0 either way and records the outcome in the volume, and the worker's
`render-claude-md` step reports it on readiness.
