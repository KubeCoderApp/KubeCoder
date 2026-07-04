# Environment operations

`EnvironmentService` (`environment_service.py`) is the mutating half of surface ①. Every operation
follows one shape: **validate synchronously** (so a bad request gets an immediate 4xx), then run the
slow work **asynchronously** on a `ThreadPoolExecutor`, returning the env in its pending state; the
[watch](../state/watch.md) drives convergence and the [event reconciler](../surfaces/events.md) emits
the terminal event.

## The operations

- **create** — validate repo format → namespace whitelist → [admission](admission.md); write
  `metadata.json` (`op=create`), record the recent, schedule the bring-up.
- **start** — re-check admission (excluding the env's own slot), clear any recorded error, set
  `op=start`, schedule the same bring-up, which reuses the env's existing control + self-action tokens
  (D128, [provisioning.md](provisioning.md)). Idempotent (`running` → 200).
- **stop** — set `op=stop` and delete the pod; the folder, Service, and LB IP are kept. The watch sees
  the pod go and derives `stopped`. Refused while the env is being deleted.
- **kill** — the force escape hatch: set `op=stop` and **force-delete** the pod (immediate, zero
  grace) regardless of the env's current state, so a pod wedged in a transitional state
  (`stopping`/`starting`/`provisioning`) that a graceful stop can't clear is removed and the env
  converges to `stopped`. Differs from stop only in the forced deletion — only the pod is touched
  (folder, Service, LB IP, Secret, ConfigMap kept); idempotent (pod-less → 200), refused while the
  env is being deleted (slice 051, D111).
- **reset** — permitted **only** on a `stopped` env (every other status, including `error` and
  `running`, is refused 409). It re-checks admission, clears the error, reuses `op=start`, and
  schedules the bring-up with `reset=True` so it wipes `work/` first (slice 030). `metadata.json`, the
  service-data subfolders, and the shared home all survive; the wiped checkout is re-cloned.
- **delete** — set `op=delete` and schedule the teardown. A `404` (already gone) is treated as success
  by the bot.

The bring-up and teardown internals (clone, manifest, compose, apply order; the reverse teardown) are
in [provisioning.md](provisioning.md).

## Rename — the display name (D112/D113)

An environment has an **optional display name**, separate from its immutable `env_id` (the
Kubernetes object name). It is metadata only, so it lives in `RenameService` (not the lifecycle
`EnvironmentService`) and `POST /environments/{envId}/rename` is **synchronous** — there is no
bring-up. When unset the name **falls back to `env_id`** everywhere it is shown; clearing reverts to
`env_id`.

- **Set / clear.** The request name is **trimmed** and the trimmed value stored (`" foo "` → `foo`);
  a blank / whitespace-only result **clears** it (it is never stored as the name). Returns `200` with
  the updated `Environment` (its `name` is the set value, or null when cleared).
- **Validation.** Refused `422` when the trimmed name exceeds **64 characters** or is not
  `str.isprintable()` (rejects newline / tab / control chars while allowing interior spaces).
- **Uniqueness.** The display label must be unique across environments: a trimmed name that
  case-insensitively matches **another** env's label (its name if set, else its `env_id`) is refused
  `409` with a **distinct `name-conflict` problem type** (a deliberate controller-local slug, kept
  out of the `ProblemType` enum so it stays off the worker Go-codegen closure; a future Go-regen can
  canonicalize it). A self-rename to the env's own current name is a no-op; a clear is always allowed.
- **Guards.** Refused `409 conflict` (the generic slug) while the env is `deleting`, `404` for an
  unknown env; otherwise permitted in **any** state (it is metadata only).
- **Persistence + delivery.** The name persists on `metadata.json` (survives stop / start / reset /
  pod restart) and is delivered into the pod at bring-up as the `KUBECODER_ENVIRONMENT_NAME` pod env
  var (**omitted** when unset). The worker writes it to `/run/kubecoder/env-name` — an `emptyDir` the
  controller mounts on the env dev container — so the in-pod shell prompt can show it, falling back to
  the pod hostname when the file is absent (D113).
- **Live push.** Renaming a **running** env best-effort pushes the change to that env's worker (a
  surface-③ call) so the running pod's prompt updates without a restart. The push is **non-fatal** —
  the name is durable in metadata regardless — and is skipped when the env is not running.

## Failures are recorded, not raised

`create`/`start`/`reset` all share one `_bring_up`, and `delete` runs `_teardown`; both catch
**everything**. A failure in the async half has no pod to read a Failed phase from, so it is recorded
on `metadata.json` (status `error`) and emitted as `environment.error`, never left as an uncaught
worker-thread exception. An invalid manifest is recorded as a `validation_error`; anything else as
`internal`. The env is retained for the operator to inspect and Retry (which re-runs the idempotent
bring-up — see [imperative-client.md](../kubernetes/imperative-client.md) and
[recovery.md](recovery.md)).
