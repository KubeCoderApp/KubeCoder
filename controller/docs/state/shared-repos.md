# Shared project repos as state (D122)

A manifest extra-repo marked `shared: true` is cloned **once per project** and mounted into every env
of that project, so the project's environments work in one tree instead of one checkout each. That
makes a shared clone a **project** resource with a lifecycle no single env controls — which is the
whole subject here: where it lives, when a copy of it becomes dead weight, and what garbage-collects
it. The pool layout it sits in is [storage-and-metadata.md](storage-and-metadata.md); how the clone
reaches a pod is [mounts.md](../kubernetes/mounts.md).

## Clone-once into `repos/<repo-slug>/`

The clone lands at `<slug>/repos/<repo-slug>` — a **sibling** of the project's `envs/`, never inside
any env's `work/`. The directory name is `gitclient.repo_slug`: the GitHub-HTTPS-only `owner/Name`
parse, slugified. That derivation is called by the clone side, the mount side, the pod annotation and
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
  occupying the share.
- **orphaned** (project-wide): a clone at `repos/<repo-slug>` that **no** env of the project marks
  shared.

Neither is ever auto-deleted. The report surfaces as a `warning` on the env's
[issues channel](issues-channel.md) naming the copies, plus `cleanup_pending` alongside it carrying
the actionability.

## The index is built once per request, and fails safe

Orphaned detection is a claim about *every* env of a project, so it runs off a project-wide index.
`DeadWeightDetector.build_index(env_ids)` groups the ids by slug and, per project, unions each env's
`shared` extra-repos into a `ProjectShare` — a `repo_slug → url` map plus a `complete` flag.

**A read failure widens the uncertainty rather than narrowing the union.** A missing record, an
unreadable, invalid or absent manifest, or an unparseable shared URL sets `complete = False` for that
project; the flag starts true and only ever flips false, and it never removes an entry from `shared`.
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
never detected and so never deleted. Detecting nothing is a **success** with an unchanged env, not a
refusal — the action means "make it so", and running it twice is the same as running it once.

Each removal is bounded twice over: the service rejects a location it will not address at all, and the
storage primitive `resolve()`s the target and proves it lands **strictly inside** the env's `work/` or
the project's `repos/` before any `rmtree`, so a symlink in the tree cannot redirect a delete outside
it, and a `.`-like location cannot wipe a whole root. The removals are per copy and not transactional:
when one is refused the others are already gone, so the action answers `409` with both counts and
asserts nothing about a cause.

## The GC runs weekly, due-based

A shared clone is mounted read-write into several env pods at once, so its in-pod auto-gc is disabled
at clone time (`gc.auto=0`) — a `git gc` firing inside an env pod under concurrent multi-env access is
exactly what nobody wants. The controller does the collecting instead (`shared_repo_gc.py`): a pass
walks every `repos/<repo-slug>` on the share carrying a `.git` dir and GCs the ones that are due.

Due-ness survives restarts because it is stored per clone, not held in the process: a marker at
`<clone>/.git/kubecoder-gc-stamp` records the last GC as an explicit ISO-8601 timestamp, and a clone is
due once it is `WEEK` old or has no marker. The marker lives inside `.git` so it is out of the
operator-visible tree, invisible to `git status`, and removed with the clone when it is cleaned up;
storing a timestamp rather than reading an mtime is what makes the pass deterministically testable with
an injected clock. The loop ticks daily and the due check gates the actual work, so frequent deploys
never exceed the weekly cadence. One clone's failure never aborts the pass, and a pass failure never
kills the loop. Where the loop sits in the lifespan is
[startup-and-daemons.md](../architecture/startup-and-daemons.md).
