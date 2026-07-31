# Sync and the restart fingerprint

`POST /environments/{envId}/sync` reconciles a **running** env to its current on-disk manifest
(`sync_service.py`), and `restart_fingerprint.py` is how it decides what a manifest edit costs. Sync
spans git, the fingerprint and the lifecycle service, so it is its own per-env service alongside the
tunnel and session proxies. The manifest errors it maps are [manifest-guards.md](manifest-guards.md);
the restart it triggers is the ordinary stop→start of [operations.md](operations.md).

The order is fixed: resolve the running env (`404` unknown, `409` not-running) → re-read the on-disk
manifest and default `cwd` exactly as `_bring_up` does → compose a candidate → read the running pod
and Service → detect deltas → mode-gate → clone what is missing → restart if asked. The whole body
is blocking (git, disk, k8s), so the route runs it off the event loop.

## Light touch (D090)

Sync **never pulls and never deletes** an already-present checkout. A present repo — clean or holding
in-flight work — is left exactly as it was, and a checkout dropped from the manifest stays on disk.
The only repo mutation a sync makes is **cloning a missing extra repo**, through a thin
clone-if-absent shim over the same never-pull rule bring-up follows
([provisioning.md](provisioning.md)). A fresh work-tree clone is handed to the env uid; a fresh
shared clone additionally gets `gc.auto=0` and its own recursive chown, because it lives outside
`work/` where the work-tree chown never reaches.

Because cloning is the only mutation, the result reports **only the repos it cloned**. Each
`RepoSyncResult` carries its checkout `path` — a shared repo keyed by its `/work` mount path, exactly
like a non-shared extra — and an `outcome` that is always `cloned`, the sole `RepoSyncOutcome` value
the contract defines. There is no skip reason, because a skipped repo is not reported.

## The nine fingerprint members

Some manifest edits can only take effect by recreating the pod. One extractor runs identically over
each side's `(pod, service)` pair — the running objects and the freshly composed candidate — and
reduces each to nine value-normalized, sorted members; the deltas are the members that differ:

`profile` (the dev container's image plus its non-memory resources) · `memory` · `services` · `ports`
· `secrets` · `github` · `tools` · `shared-repos` · `env`.

The dev container is matched by the profile's `mainContainer.name`, falling back to the container
carrying the control port. That control port and the control-token env var are excluded from `ports`
and `secrets`, which are otherwise the dev container's port list and its catalog-Secret
`secretKeyRef` projections; `github` is the `GH_TOKEN` projection's catalog key alone, absent exactly
when the github level is none. `services` joins the pod's init containers with the Service's
`{name}-{port}` ports, minus the fixed `home-seed` init and minus anything the pod names as a tool.

**Noise discipline.** Only these nine members are compared, never a deep pod diff, so Kubernetes'
own defaulting outside them is ignored by construction. Within a member, scalars are compared and
every list is sorted: port *numbers*, memory in parsed bytes, cpu in millicores, so `4Gi` vs
`4096Mi` and `1` vs `1000m` are equal.

**Everything else is excluded by construction, not by an exclusion rule** — repo content, `cwd`,
`ref`, `setup`, `preamble`, the *ordinary* (non-`shared`) extra-repo list, `packages`. A
non-composition edit therefore yields an empty delta because nothing reads it, which is why adding a
member never quietly makes some other edit visible. `instructions` (D147) is the worked example: it
rides `env.json` on the env ConfigMap rather than the pod spec, and the fingerprint reads nothing
from the ConfigMap ([pod-composition.md](../kubernetes/pod-composition.md)).

**Two members ride a composer-stamped annotation, because the pod cannot otherwise self-identify
them.** Tool sidecars and catalog-service sidecars are both non-fixed init containers, so the
composer lists the tool names on one controller-internal pod annotation and the sorted
`"<path>=<repo-slug>"` shared-repo mount pairs on another; both sides read them order-independently.
A shared repo belongs in the fingerprint because it adds a hostPath overmount at `/work/<path>`, so
an add, remove or toggle changes the pod's mount set (D122); an ordinary extra never touches the
annotation, and an absent annotation reads empty on both sides, so neither produces a spurious
restart.

**`tools` compares a sidecar's whole content** — image, `workingDir`, env and resources — with two
deliberate omissions. The parity `HOME` the controller injects onto every tool sidecar (D117,
[build-toolchains.md](../kubernetes/build-toolchains.md)) is always the same constant and a user-set
tool `HOME` never wins, so it carries no restart signal and is skipped. And only `limits`
participate: capacity is governed by the env count cap and every composed container's memory request
is booked at 0 ([admission.md](admission.md)), so a tool's *request* has nothing to compare, while a
genuinely different limit still restarts.

The container **command** is not a member either, and cannot be: nobody authors it. It is the
composer's own exec-daemon argv, derived from the container name
([sidecars.md](../kubernetes/sidecars.md)), so there is nothing an operator or repo author could
change for it to notice.

**`env` is the merged setup-wide profile plus per-project manifest plain `env` (D167)**, so it moves
on a profile edit as well as a manifest one. It needs no annotation, unlike the two above: the values
are literally on the running dev container, so one extractor reads both sides. It carries the
*user's* set only, isolated by two filters — an entry must carry **no `valueFrom`**, and its name
must not be platform-owned by the same `is_platform_env_name` rule both authoring levels validate
against, so this third consumer cannot drift from them. The `valueFrom` test is what drops every
`secretKeyRef`: the manifest's named secrets and `GH_TOKEN` are covered by their own members, while
the per-env control and self-action tokens are in no member at all — they target the per-env Secret
rather than the catalog, and a freshly minted self-action token must not read as a delta.

The test is on `valueFrom` rather than on the presence of a `value` key, and a qualifying entry with
no `value` reads as `""`. The two are equivalent on the composed candidate but not on the running
pod: `core/v1.EnvVar` declares `Value` with `json:"value,omitempty"` while `ValueFrom` is a pointer,
so an empty-string value — legal at both authoring levels — is composed onto the pod and read back
off the API server with the key absent. Keying on `value` would give the running and candidate sides
different member values for one configured variable: a permanent `env` delta no restart can clear.
`tools` normalizes empty tool-env values identically, but does *not* also filter `valueFrom`, because
a catalog toolchain sidecar may carry a raw `valueFrom` entry the member is meant to cover.

## The mode gate

- **safe-sync** with deltas → `409 restart-required`, the deltas riding the problem body; no mutation
  at all, so nothing is cloned either.
- **safe-sync** with no delta, or **partial-sync** → clone missing repos and converge the
  HTTPS-offload front Services from the already-composed candidate; never restart. Partial-sync
  returns the detected-but-unapplied deltas.
- **full-sync** → clone missing repos, then trigger the existing stop→start restart, which converges
  the front Services through bring-up rather than here; returns `restartPerformed = true`. The
  restart is *initiated*, not awaited.

Only full-sync deletes the pod.
