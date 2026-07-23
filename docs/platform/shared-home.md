# Shared home storage

Every env pod shares **one durable ZFS home** (D061). There is no per-env home, no CephFS, and no
history archival — the storage model matches the single-node, "one box, many shells" reality of the
homelab.

## One home, shared

A single ZFS dataset provides the durable home (`/home/<user>`) mounted into every env pod. Choosing
one shared ZFS home over per-env volumes (and over the earlier CephFS direction) removes two sync
subsystems and a CephFS dependency, and fits how the operator actually works: many environments, one
machine, one home.

- **Only the controller mounts the durable share** (D034). Env pods receive the home but are not
  given the broader sensitive shares — keeping those off the low-trust env pod.
- An env's working files live under its own folder keyed by `env-id` (see
  [no-database.md](../conventions/no-database.md) for the key); the home is the durable, shared part.

The pool root is organized **per project** (D122): it holds one `<slug>/` dir for every project that
has an env (plus `system/`), and each `<slug>/` nests env-**unique** `envs/<hash>/` folders alongside
env-**shared** `repos/<repo-slug>/` clones. `<slug>, <hash>` is the slug/suffix split of the env-id;
the env-id (the Kubernetes object/label/DNS name) is unchanged — only the on-disk path nests. A repo a
manifest marks `shared` is cloned once into the project's `repos/` and hostPath-mounted into every env
of the project, so a project's environments share one working tree; the per-env storage under
`envs/<hash>/` (work, state, the home overlays, the sidecar data) stays env-unique. See the
controller's [storage layout](../../controller/docs/state/storage-and-metadata.md) for the shared-repo
clone/GC/dead-weight model and the enumeration rework.

### Three home tiers

The single `/home/<user>` mount is split into three tiers (D096); the controller composes them as
overlays on the env pod and provisions their on-share backing (see the controller's
[storage layout](../../controller/docs/state/storage-and-metadata.md) and
[pod composition](../../controller/docs/kubernetes/pod-composition.md) docs):

- **Shared** — the one ZFS home itself. Anything not overlaid resolves here: `~/.claude`,
  `~/.claude.json` (the operator's MCP config — the worker's writes to it are locked, atomic, and
  merge-only-worker-keys so they interoperate with Claude Code's own directory lock rather than
  clobber, D138; see the worker's
  [`~/.claude.json` write discipline](../../worker/docs/setup/claude-json-write-discipline.md)),
  `.vscode-cli-shared`, the shell dotfiles, and the git identity/credentials. **`~/.gitconfig` and `~/.git-credentials` are deliberately shared across
  every env** — an operator-accepted trade-off (cross-env credential visibility, and a small startup
  git-lock contention window), not an oversight. A future reader should not "fix" it. `~/.claude`
  itself stays shared too — its `settings.json`, the SessionStart hook, and `record_session.sh` live
  here — but the **per-env Claude preamble is no longer a shared-home file** (see below).
- **Per-pod** — no home directory is a per-pod `emptyDir` overlay any more: the controller's
  image-seeded overlay list is empty (D116 re-tiered `.npm-global` to the per-env persistent tier, and
  slice 105 moved `.vscode-cli-data` there too). The one per-pod home mount is `.local`, a Kubernetes
  ImageVolume mounting the local-home image's root directly — distributed by the kubelet, not seeded.
- **Per-env persistent** (`hostPath` under `<env-id>/home/<dir>`) — a controller system list
  (`.cache`, `.npm`, `.vscode-cli-servers`, `.vscode-server`, `.vscode-remote-containers`,
  `.npm-global`, `.vscode-cli-data`) unioned and deduplicated with **two** author-supplied sources: the manifest's
  `homeOverlays` and the `homeOverlays` of every toolchain **selected and present in the catalog**
  (D115). So a *toolchain*, not only a repo, extends this tier — a toolchain that needs a durable
  home path declares it on its own catalog entry instead of leaving that requirement to every repo
  that selects it. Each dir is durable per-env host storage (like the work tree), **starts empty**
  (never image-seeded — the dev image no longer bakes content into `.cache`/`.npm`), and survives a
  pod restart / stop→start. `.vscode-cli-data` joined this tier in slice 105, so an env's
  `code_tunnel.json` tunnel identity survives the pod — the basis for reusing the same tunnel on a
  restart and for the controller reclaiming its reservation slot off `/zfs` after the pod is gone (see
  the controller's [tunnel reservations](../../controller/docs/lifecycle/tunnel-reservations.md)). The
  union order, the dedup rule, the rejections (a collision with a
  non-persistent tier, a clashing derived volume name, an invalid Kubernetes name) and the single
  helper that drives both the pod mounts and the host-side provisioning are in the controller's
  [pod composition](../../controller/docs/kubernetes/pod-composition.md) doc.

**An overlay masks whatever the image baked at that path.** Mounting a per-env dir at `$HOME/<dir>`
hides the image's own content there, so a toolchain (or a repo) that declares an overlay must **not**
also bake content into that path — the image has to populate it at runtime instead. The frontend
toolchain is the worked example: it sets `COREPACK_HOME=/home/ubuntu/.corepack` and deliberately
ships **no** `corepack prepare` bake, letting the first `pnpm` invocation populate the
overlay-mounted cache.

### The per-env Claude preamble is container-local, not shared (D137)

The per-env Claude preamble — the `CLAUDE.md` the worker renders from the env's manifest instructions, which
Claude Code loads as memory for every session — is **not** a shared-home file. It is rendered to
`/etc/claude-code/CLAUDE.md`, Claude Code's system-level memory path, on a **per-pod, unshared** mount:
re-rendered from the manifest on every start and never visible to another environment. It was
previously rendered into `~/.claude/CLAUDE.md` in the one shared home, so every env saw every other
env's preamble (cross-env preamble pollution); the container-local path ends that. Only the **per-env preamble** relocates — `~/.claude`
itself (its `settings.json`, the SessionStart hook, `record_session.sh`) remains shared. The controller
provides the writable location the worker renders into: a per-pod ephemeral `emptyDir` at
`/etc/claude-code`, mounted only on the dev container (the mount mechanism is in the controller
[pod composition](../../controller/docs/kubernetes/pod-composition.md) doc).

### Operator skills belong in the shared home (D162)

Operator Agent Skills reach an env as **operator content in the shared `~/.claude` tier**, seeded
exactly as `~/.claude.json` and the claude.ai credential are: either hand-written at
`~/.claude/skills/<name>/SKILL.md`, or installed from a Claude Code **plugin marketplace** the
operator keeps in a repo of their own. Claude Code's plugin state — `~/.claude/plugins/`, holding the
known marketplaces, the installed set and the cloned repos — is itself shared-home content, so a
marketplace installed once is there for every env pod, through the same tier and with the same
posture as the credential beside it. **KubeCoder ships no delivery seam for skills either way** — no
controller config field, no chart value, no mount. None is needed: the shared home already reaches
every env pod, no overlay covers `~/.claude` (the controller's image-seeded overlay list is empty and
`.claude` is not a per-env persistent overlay), and the worker writes only `settings.json`, the
SessionStart hook and `~/.claude/kubecoder/` beside them. That nothing exists here is the design, not
an omission to close.

The skills are **not KubeCoder's, and no repo in this project holds them**: they are what a *user* of
KubeCoder writes for their own deployment, about their own environments. This deployment's happen to
live in a marketplace repo checked out next to this one — that repo is the operator's config, not a
KubeCoder component, and a future reader should not absorb it into the product on the strength of its
proximity. If it were in scope, the marketplace would be in this repo, which is exactly what it must
not be.

This is D137's argument rather than an exception to it. The preamble had to leave the shared home
because it is **per-env** — it renders `.GithubLevel` and the kube write-grants, and a shared file
cannot be per-env. Skills are **deployment-wide** operator content that should be byte-identical in
every env, so the same reasoning puts them in it.

That is also what rejects the alternative — a controller config field naming an operator ConfigMap,
mounted into every env pod. Not because the mount would do harm: it would project the same
byte-identical content to every env that the shared home already delivers, which is precisely why it
is **redundant** rather than wrong — a second delivery path for content the existing one already
carries. It would not have worked as drawn either, since ConfigMap keys cannot contain `/` and a flat
projection therefore cannot produce the `skills/<name>/SKILL.md` directory the loader requires; but
that is a fault in the mechanism, not the reason to reject the idea.

What the ConfigMap would genuinely have bought is knowingly forfeited: declarative Argo/Helm
delivery, and read-only protection against an in-pod Claude editing its own skills. Both lose for the
same reason they already lose for `~/.claude.json` and the claude.ai credential — this is those
files' posture too, by deliberate operator choice, and a future reader should not "fix" it.
Version-controlled delivery, where it is wanted, is operator-side and outside the product — a
marketplace repo is exactly that, and it buys the review trail the ConfigMap promised without asking
KubeCoder for a seam to do it through. A hand-seeded skill keeps the other half of the trade: edit a
description and the next session sees it, with no helm upgrade and no pod restart. That matters
because a skill's description is what decides whether it is invoked at all.

## No archival

There is **no history archival** of an env's home or work. A deleted env's storage is removed (see
the bot's delete-confirm copy, which states this to the operator). The durable thing is the shared
home, not a per-env snapshot history.
