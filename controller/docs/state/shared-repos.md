# Shared project repos as state (D122)

A manifest extra-repo marked `shared: true` is cloned **once per project** and mounted into every env
of that project, so the project's environments work in one tree instead of one checkout each. That
makes a shared clone a **project** resource with a lifecycle no single env controls — which is the
whole subject here: where it lives, when a copy of it becomes dead weight, and who collects it. The
pool layout it sits in is [storage-and-metadata.md](storage-and-metadata.md); how the clone reaches a
pod is [mounts.md](../kubernetes/mounts.md).

## Clone-once into `repos/<repo-slug>/`

The clone lands at `<slug>/repos/<repo-slug>` — a **sibling** of the project's `envs/`, never inside
any env's `work/`. The directory name is `gitclient.repo_slug`: the `owner/Name` parse — HTTPS on
the deployment's configured clone host only ([provisioning.md](../lifecycle/provisioning.md)) —
slugified. That derivation is called by the clone side, the mount side, the pod annotation and
the detector alike, so the same URL referenced by several envs — whatever mount `path` each chose —
resolves to one folder. An unparseable URL, or a slug that is unsafe or duplicated, is refused at
admission.

Clone-if-absent holds (D045): a present shared checkout is never pulled, fetched or reset. Because the
clone sits outside every env folder, a reset and a delete leave it intact by construction
([storage-and-metadata.md](storage-and-metadata.md)). A freshly created clone is chowned recursively
to the home uid — `chown_env_work` only walks `envs/<hash>/work/` and never reaches `repos/`.

## Dead weight is a copy nothing uses

Two shapes of leftover are possible, and the controller reports both rather than deleting either
(`dead_weight.py`):

- **shadowed** (per-env): a checkout still at `envs/<hash>/work/<path>` for a repo the env marks
  shared. The running pod never sees it — the `/work/<path>` overmount hides it — while it goes on
  occupying the share. This pass is **skipped entirely** for an env in
  [recovery mode](../lifecycle/recovery-mode.md): the floor its pod was composed from declares no
  `repos`, so that pod carries no overmount and nothing under its `work/` is shadowing anything —
  every copy the refused file could name is the live tree the agent is working in. The skip reads
  the durable mode, so a merely *stopped* recovery env is skipped too. The gate sits inside
  `detect`, so it binds the cleanup action below exactly as it binds the report.
- **orphaned** (project-wide): a clone at `repos/<repo-slug>` that **no** env of the project marks
  shared.

Neither is ever auto-deleted. The report surfaces as a `warning` on the env's
[issues channel](issues-channel.md) naming the copies, plus `cleanup_pending` alongside it carrying
the actionability.

**The primary repo's own checkout is never dead weight**, whatever the on-disk manifest says. It is
where `.kubecoder/config.yaml` lives, so reporting it hands the environment's defining manifest to the
deletion path below. A manifest landing an extra there is refused at admission
([manifest-guards.md](../lifecycle/manifest-guards.md)) — but the detector reads
`.kubecoder/config.yaml` straight off disk itself, past no admission seam at all, so the guard alone
does not reach it: an operator who edits `.kubecoder/config.yaml` in the pod and lists **without
restarting** gets there, as does any environment created before that guard existed. So the detector
skips an extra landing on the primary's directory before it applies the shadowed test, deciding from
the env's own create reference in `EnvMetadata` rather than from the file it read. Orphaned detection
needs no such skip: it only ever reports pool clones under `repos/`.

## The index is built once per request, and fails safe

Orphaned detection is a claim about *every* env of a project, so it runs off a project-wide index.
`DeadWeightDetector.build_index(env_ids)` groups the ids by slug and, per project, unions each env's
`shared` extra-repos into a `ProjectShare` — a `repo_slug → url` map plus a `complete` flag.

**Anything that leaves an env's shared set unknown widens the uncertainty rather than narrowing the
union.** A missing record, an unreadable, invalid or absent manifest, an unparseable shared URL, or a
sibling in [recovery mode](../lifecycle/recovery-mode.md) — whose file describes nothing that is
mounted and so is void as evidence — sets `complete = False` for that project; the flag starts true
and only ever flips false, and it never removes an entry from `shared`.
An incomplete union **suppresses all orphaned detection** for the project, so a clone another env
still shares can never be reported orphaned — and therefore never deleted. The window this closes is
routine, not theoretical: a sibling env mid-reset has its `work/` wiped for a multi-second window,
manifest included. It self-heals as soon as the manifest reads again. Shadowed detection is per-env
and unaffected, and `detect` is additionally fault-isolated per env — any failure degrades that env's
list to `[]` rather than blanking the whole snapshot.

**The index build is the seam both consumers share.** The `Environment` projection builds it (once
across every env for a list, over the one env's project for a single get) and the cleanup action
rebuilds it the same way, over the ids of the target env's project. Both then call the same `detect`.
That is what makes the action's safety structural rather than a matter of vetting a caller's input.

## Cleanup is bulk, re-detected, and the only deletion path

`POST /environments/{envId}/repos/cleanup` takes no request body: it re-detects the env's dead weight
through that shared seam and removes exactly what it detected, nothing else (`repo_cleanup_service.py`).
A still-shared clone, a live work tree, and an incomplete-union project's would-be-orphaned clone are
never detected and so never deleted. The `200` names every copy it removed (`removedCopies`), and
detecting nothing is a **success** with an unchanged env and an empty list, not a refusal — the
action means "make it so", and running it twice is the same as running it once.

Each removal is bounded twice over: the service rejects a location it will not address at all, and the
storage primitive `resolve()`s the target and proves it lands **strictly inside** the env's `work/` or
the project's `repos/` before any `rmtree`, so a symlink in the tree cannot redirect a delete outside
it, and a `.`-like location cannot wipe a whole root. The removals are per copy and not transactional:
when one is refused the others are already gone, so the action answers `409` with both counts and
the copies on each side (`removedCopies`, `leftInPlaceCopies`), and asserts nothing about a cause. The delete loop is followed by a
[reconcile](../surfaces/env-state-stream.md) on both exits, so what it removed reaches the pushed
env state and the bot's card as it lands.

## Git collects it, in the pod (D198)

The controller runs no garbage collection over the pool, and a fresh clone is left at git's
**defaults** — nothing sets `gc.auto` on it. The collector is git's own auto-gc, firing inside an env
pod off the operator's own git commands.

That placement is the point. The pod runs as the home uid and the clone is chowned to it, so
everything auto-gc writes stays owned by the identity that has to go on committing. Collecting from
the controller instead means running as **root** over a home-uid-owned tree: git refuses that outright
as dubious ownership, and suppressing the refusal only buys root-owned packs, reflogs and
`.git/logs/HEAD` — after which *every* commit in every pod holding that clone fails with a permission
denial on the reflog. There is no controller-side substitute for the same reason.

Several env pods of one project can hold the same clone open at once, and that needs nothing designed
against it: git takes `$GIT_DIR/gc.pid` for the duration of a collection, so a concurrent auto-gc on
the same clone declines rather than racing. Their pod-start setup is the concurrent run that is
designed against: the worker runs a checkout's setup statements under a lock in its `.git`, one env
at a time ([advisory.md](../../../worker/docs/setup/advisory.md), D266).

So the only controller-side **git** write into a shared clone is the initial clone itself, immediately
followed by the recursive chown above: a present clone is never pulled, fetched or reset (D045), and
the pool's only other controller-side mutation is EP-01 removing an orphaned clone whole.
