# Environment operations

The mutating half of surface ①: `EnvironmentService` (`environment_service.py`) for the seven
lifecycle ops and `RenameService` (`rename_service.py`) for the display name. Every lifecycle op
follows one shape — **validate synchronously**, so a bad request gets an immediate 4xx, then run the
slow work **asynchronously** on a `ThreadPoolExecutor`, returning the env in its pending state. The
[watch](../state/watch.md) drives convergence and the [reconciler](../surfaces/change-reconciler.md) publishes
the terminal state. Bring-up and teardown internals are [provisioning.md](provisioning.md); the
serialization between the two halves is [gate.md](gate.md).

## The seven lifecycle operations

- **create** — validate the `owner/Name` repo format → the display name's format, when one is
  given → namespace whitelist → the name's uniqueness → [admission](admission.md); write
  `metadata.json` (`op=create`, carrying the [managing client](#the-managing-client-d296) and the
  display name where the request gave them), record the recent, schedule the bring-up. Answers
  `202` with a `Location` header. The name's two checks are the rename's own
  ([below](#rename--the-optional-display-name-d112d113)); its uniqueness is checked before
  admission, so the stable refusal is answered before the transient one.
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

## The managing client (D296)

An environment may be **managed** by a client: a program that creates, resets and deletes
environments of its own, beside the operator's. A create that sends `managed: true` records, as the
record's `managedBy`, the name of the client principal the call authenticated as — **from the
bearer, never from the body**, so the manager can be neither wrong nor forged. The route is
operator-only, so the caller is always a named client, and the body has no field that could name
one ([`CreateEnvironmentRequest`](../../../docs/api/controller-api.md#post-environments--create-an-environment)
forbids unknown fields). The name is the controller's one spelling of a client name
(`auth.normalize_client_name`). Every caller behind the fleet MCP adapter is the one client `mcp`.

- **Set once.** `new_metadata` is its only writer, so every mutator's read → copy → write keeps it
  through start, stop, restart, rename and reset, and the [repair](../state/metadata-repair.md)
  salvages it. Nothing changes or clears it.
- **A plain string, not a reference.** It is not checked against the
  [client registry](../architecture/client-credentials.md): revoking a client leaves its name on the
  environments it managed, and a client later minted under the same name manages them.
- **It grants nothing and refuses nothing.** Any operator client may stop, reset or delete a managed
  environment; a client keeping to its own is a convention its callers follow, not a guard.
- **What reads it** is what keeps a managed environment out of the operator's way: the list route's
  `managedBy` filter ([route-inventory.md](../architecture/route-inventory.md)), the timer and
  prompt-run pick, which never takes one ([runs.md](../timers/runs.md#the-pick)), and, client-side,
  the desktop view's default list
  ([environment-lists.md](../../../vscode-desktop/docs/environment-lists.md)).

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
- **Given at create.** A create may carry the name from the start, held to the same rules by the
  same two module functions — `normalize_display_name` (trim, blank is no name, the format check)
  and `require_unique_label` — so a bad name is a `422` and a taken one a `409 name-conflict`, each
  creating nothing. The name is on the record before the first bring-up, which delivers it as it
  delivers a rename's.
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
