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
  `op=start`, schedule the same bring-up with a fresh control token. Idempotent (`running` → 200).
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

## Failures are recorded, not raised

`create`/`start`/`reset` all share one `_bring_up`, and `delete` runs `_teardown`; both catch
**everything**. A failure in the async half has no pod to read a Failed phase from, so it is recorded
on `metadata.json` (status `error`) and emitted as `environment.error`, never left as an uncaught
worker-thread exception. An invalid manifest is recorded as a `validation_error`; anything else as
`internal`. The env is retained for the operator to inspect and Retry (which re-runs the idempotent
bring-up — see [imperative-client.md](../kubernetes/imperative-client.md) and
[recovery.md](recovery.md)).
