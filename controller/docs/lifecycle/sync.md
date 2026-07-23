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
change, a shared-repo mount change, an `env` change) can only take effect by recreating the pod. Sync
detects them with a **restart fingerprint** (`restart_fingerprint.py`): it reduces both the running pod
(+Service) and a freshly-composed candidate to nine value-normalised, sorted members — `profile`,
`memory`, `services`, `ports`, `secrets`, `github`, `tools`, `shared-repos`, `env` — and the deltas are
the differing members. Everything else (repo content, `cwd`, `ref`, `setup`, `preamble`, the *ordinary*
(non-`shared`) extra-repo list, `packages`) is deliberately **not** in the fingerprint, so a
non-composition edit yields an empty delta by construction. A **shared** extra repo is the exception:
it adds a hostPath overmount at `/work/<path>`, so an add/remove/toggle changes the pod's mount set and
lands in the `shared-repos` member (D122). Resources are value-compared (so `4Gi` vs `4096Mi`, `1` vs
`1000m` are equal); tool sidecars are told apart from catalog-service sidecars by a pod annotation the
composer stamps.

The `env` member is the **merged** setup-wide profile + per-project manifest plain `env` (D167), so it
moves on a profile edit as well as a manifest one. It needs no composer annotation, unlike `tools` and
`shared-repos`: the values are literally on the running dev container, so one extractor reads both
sides. It carries the *user's* set only — an entry qualifies by carrying no `valueFrom` and by having
a name the platform does not own, by the same `is_platform_env_name` rule both authoring levels
validate against. The `valueFrom` test is what drops `POD_NAME`'s `fieldRef` and every `secretKeyRef`:
the manifest's named secrets and `GH_TOKEN` are covered by the `secrets` and `github` members instead,
while the per-env control and self-action tokens are in no member at all (they target the per-env
Secret, not the catalog, and a freshly minted self-action token must not read as a delta).

That test is deliberately on `valueFrom` rather than on the presence of a `value` key, and a
qualifying entry with no `value` reads as `""`. The two are equivalent on the composed candidate but
not on the running pod: Kubernetes' `core/v1.EnvVar` declares `Value` with `json:"value,omitempty"`
(and `ValueFrom` as a pointer), so an empty-string `env` value — which the shared `ManifestEnv` model
declares legal at both authoring levels — is composed onto the pod but read back off the API server
with the key absent. Keying on
`value` would give the running and candidate sides different member values for the same configured
variable, i.e. an `env` delta that no restart can clear.

The `tools` member applies the same empty-value normalisation to a tool sidecar's env, for the same
`json:"value,omitempty"` round-trip asymmetry: a tool declaring an empty-valued env var would
otherwise report a perpetual `tools` delta (#286). `tools` normalises only the value half — it does
*not* also filter `valueFrom`, because a catalog toolchain sidecar may carry a raw `valueFrom` env
entry the member is meant to cover.

`env` is in the fingerprint for the reason
[D147's `instructions` is not](../kubernetes/pod-composition.md): an env var is baked into the pod
spec, so a running pod cannot absorb a change to one in place, while
the CLAUDE.md instruction projection rides `env.json` on the env ConfigMap — never the pod spec — and
the fingerprint reads nothing from the ConfigMap. That exclusion is by construction, not by an
exclusion rule, so adding this member does not make an instructions edit visible.

The request `mode` gates the outcome:

- **safe-sync** with deltas → `409 restart-required` (the deltas ride the body); no mutation.
- **safe-sync** with no delta, or **partial-sync** → clone missing repos and converge the HTTPS-offload
  front Services; never restart. Partial-sync returns the detected-but-unapplied deltas.
- **full-sync** → clone missing repos, then trigger the existing `stop`→`start` restart (which converges
  the front Services through bring-up); returns `restartPerformed = true` (the restart was *initiated*,
  not awaited).

Only full-sync deletes the pod. The whole body is blocking (git + disk + k8s), so the route runs it
off the event loop.
