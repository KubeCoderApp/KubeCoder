# Sync

`POST /environments/{id}/sync` reconciles a **running** env to its current on-disk manifest
(`sync_service.py`). It spans git + the restart fingerprint + the lifecycle service, so it is its own
per-env service alongside the tunnel and session proxies.

## Light touch (D090)

Sync **never pulls and never deletes** an already-present checkout — a present repo (clean or with
in-flight work) is left exactly as it was, and a checkout dropped from the manifest stays on disk
(amends D045). The only repo mutation a sync makes is **cloning a missing extra repo** (`sync_repo` is
a thin clone-if-absent shim — see [provisioning.md](provisioning.md)). A clone hands the new tree to
the env uid.

Because cloning is the only mutation, the result reports **only the repos it cloned**: a present or
untouched checkout is omitted entirely. Each `RepoSyncResult` carries its checkout `path` and an
`outcome` that is always `cloned` — the sole `RepoSyncOutcome` value the contract defines. There is no
skip `reason`; the fat four-outcome enum the light-touch change first kept as wire-shape surface has
been narrowed to the emittable set.

## What needs a restart, and the mode gate

Some manifest edits (a profile/image change, a memory or port change, a service/tool/secret/github
change, a shared-repo mount change) can only take effect by recreating the pod. Sync detects them with
a **restart fingerprint** (`restart_fingerprint.py`): it reduces both the running pod (+Service) and a
freshly-composed candidate to eight value-normalised, sorted members — `profile`, `memory`, `services`,
`ports`, `secrets`, `github`, `tools`, `shared-repos` — and the deltas are the differing members.
Everything else (repo content, `cwd`, `ref`, `setup`, `preamble`, the *ordinary* (non-`shared`)
extra-repo list, `packages`) is deliberately **not** in the fingerprint, so a non-composition edit
yields an empty delta by construction. A **shared** extra repo is the exception: it adds a hostPath
overmount at `/work/<path>`, so an add/remove/toggle changes the pod's mount set and lands in the
`shared-repos` member (D122). Resources are value-compared (so `4Gi` vs `4096Mi`, `1` vs `1000m` are
equal); tool sidecars are told apart from catalog-service sidecars by a pod annotation the composer
stamps.

The request `mode` gates the outcome:

- **safe-sync** with deltas → `409 restart-required` (the deltas ride the body); no mutation.
- **safe-sync** with no delta, or **partial-sync** → clone missing repos and converge the HTTPS-offload
  front Services; never restart. Partial-sync returns the detected-but-unapplied deltas.
- **full-sync** → clone missing repos, then trigger the existing `stop`→`start` restart (which converges
  the front Services through bring-up); returns `restartPerformed = true` (the restart was *initiated*,
  not awaited).

Only full-sync deletes the pod. The whole body is blocking (git + disk + k8s), so the route runs it
off the event loop.
