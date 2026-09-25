# Environment operations

The mutating half of surface ①: `EnvironmentService` (`environment_service.py`) for the seven
lifecycle ops and `RenameService` (`rename_service.py`) for the display name. Every lifecycle op
follows one shape — **validate synchronously**, so a bad request gets an immediate 4xx, then run the
slow work **asynchronously** on a `ThreadPoolExecutor`, returning the env in its pending state. The
[watch](../state/watch.md) drives convergence and the [reconciler](../surfaces/change-reconciler.md) publishes
the terminal state. Bring-up and teardown internals are [provisioning.md](provisioning.md); the
serialization between the two halves is [gate.md](gate.md).

## The seven lifecycle operations

- **create** — validate the `owner/Name` repo format → namespace whitelist →
  [admission](admission.md); write `metadata.json` (`op=create`), record the recent, schedule the
  bring-up. Answers `202` with a `Location` header.
- **start** — re-check admission excluding the env's own slot, clear the stored issues, set
  `op=start`, then schedule the same bring-up (which reuses the env's existing tokens — D128,
  [provisioning.md](provisioning.md)). Idempotent: an already-`running` env returns `200`. The issue
  clear is deliberately *after* the admission check, so a refused start leaves the recorded failure
  intact.
- **stop** — set `op=stop` and delete the pod; the folder, Service and LB IP are kept. The watch sees
  the pod go and derives `stopped`. Refused while the env is being deleted.
- **kill** — the forced escape hatch (D111): set `op=stop` and **force-delete** the pod (immediate,
  zero grace) whatever the env's current state, so a pod wedged in a transitional state
  (`stopping` / `starting` / `provisioning`) that a graceful stop can't clear is removed and the env
  converges to `stopped`. It differs from stop only in the forced deletion — only the pod is touched,
  the stored issues are never cleared, it is idempotent (pod-less → `200`), and it is refused while
  the env is being deleted.
- **reset** — permitted **only** on a `stopped` env; every other status, `error` and `running`
  included, is refused `409`. That single strict guard is the whole gate: it deliberately does not
  copy start's idempotent early returns, which would weaken the refusal. It re-checks admission,
  clears the issues, reuses `op=start`, and schedules the bring-up with `reset=True`, whose branch
  reclaims the env's tunnel reservation, clears the env folder down to `metadata.json`
  ([storage-and-metadata.md](../state/storage-and-metadata.md)) and then runs the same on-start
  tunnel recycle a start does — where the deployment composes a tunnel, the wiped identity means
  this pod registers a *new* reservation, so it takes the cap check like any other newcomer
  ([tunnel-reservations.md](tunnel-reservations.md)). Only `metadata.json` and the shared home
  survive; the wiped checkout is re-cloned and the manifest's home overlays and sidecar folders come
  back empty.
- **restart** — the one composite: validate the env's on-disk config, then **stop** followed by
  **start**. `running` only, and every refusal lands before the stop, so the old pod survives one.
  Always `202`. It is how an authored configuration change reaches a running environment
  ([restart.md](restart.md)).
- **delete** — set `op=delete` and schedule the teardown, answering `202`. A `404` (already gone) is
  treated as success by the bot.

The stop, kill and delete routes first drop the pending nudges owed to the env's interactive
sessions: an env left stopped is not woken later. The stop inside restart does not, and neither does
the upgrade roll's, since both envs come back up ([nudges.md](../surfaces/nudges.md)).

## Rename — the optional display name (D112/D113)

An environment has an **optional display name**, separate from its immutable `env_id` (the Kubernetes
object name). It is metadata only, so it lives in `RenameService` rather than the lifecycle service,
and `POST /environments/{envId}/rename` is **synchronous** — there is no bring-up. When unset the
name **falls back to `env_id`** everywhere it is shown; clearing reverts to `env_id`.

- **Set / clear.** The request name is **trimmed** and the trimmed value stored (`" foo "` → `foo`);
  a blank or whitespace-only result **clears** it and is never stored as the name. Returns `200` with
  the updated `Environment` (its `name` is the set value, or null when cleared).
- **Validation.** Refused `422` when the trimmed name exceeds `MAX_NAME_LENGTH` (64) or is not
  `str.isprintable()` — which rejects newline, tab and control characters while allowing interior
  spaces.
- **Uniqueness.** The display label must be unique across environments: a trimmed name that
  case-insensitively matches **another** env's label (its name if set, else its `env_id`) is refused
  `409 name-conflict`. That is its own `ProblemType` member, distinct from the generic `conflict` the
  deleting-state guard raises, so the bot can tell the two 409s apart — see
  [errors.md](../architecture/errors.md). A self-rename to the env's own current name is a persisted
  no-op; a clear never reaches the check.
- **Guards.** Refused `409 conflict` while the env is `deleting`, `404` for an unknown env (including
  a record that races away mid-rename); otherwise permitted in **any** state.
- **Persistence + delivery.** The name persists on `metadata.json` — surviving stop, start, reset and
  pod restart — and is delivered into the pod at bring-up as the `KUBECODER_ENVIRONMENT_NAME` env var,
  omitted when unset. The worker writes it to `/run/kubecoder/env-name`, an `emptyDir` the controller
  mounts on the dev container, so the in-pod shell prompt can show it and fall back to the pod
  hostname when the file is absent (D113).
- **Live push.** Renaming a **running** env pushes the change to that env's worker over surface ③, so
  the running pod's prompt updates without a restart. The persist is the source of truth and the push
  is a best-effort cache refresh: it is skipped when the env is not running, has no pod IP or has no
  readable control token, and **every** push failure is logged and swallowed. It therefore does not
  reuse the session resolver, which raises on not-running. The persist drives a
  [reconcile](../surfaces/env-state-stream.md) of its own before this push runs.

## Failures are recorded, not raised

`create`/`start`/`reset` share one `_bring_up` and `delete` runs `_teardown`; both catch
**everything**. A failure in the async half has no pod to read a Failed phase from, so it is appended
to the env's stored issue list at `error` severity (status `error`) and published like any other
change, never left as an uncaught worker-thread exception. Neither a manifest the
controller refuses nor an unusable secret catalog reaches here at all: both take the bring-up into
[recovery mode](recovery-mode.md), which delivers a pod rather than recording a failure
([manifest-guards.md](manifest-guards.md)). Anything else is recorded as the generic bring-up or
teardown failure. The env is retained for the operator to
inspect and Retry, which re-runs the idempotent bring-up — see
[imperative-client.md](../kubernetes/imperative-client.md) and
[stuck-env.md](stuck-env.md).
