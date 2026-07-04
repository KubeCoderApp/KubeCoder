# Stuck-environment recovery

A bring-up runs fire-and-forget on a worker thread: it applies the env's objects, then creates the
pod. If the controller **process dies between the object-apply and the pod-create**, the env is left
with objects applied, no pod, and — because the failure was a process death, not an exception — no
recorded error. Since [status is pure](../state/status-derivation.md), such an env re-derives
`provisioning`/`starting` forever and nothing recovers it. `recovery.py` is the runtime backstop.

## Detect and record — never auto-re-drive

`RecoveryService.recover_stuck` scans **every env folder on the share** (not only cached envs — a
create interrupted before its Service ever existed is on disk but unseen by the watch). An env is
**stuck** iff its op is `create`/`start`, it has no recorded error, it has no live pod, and the grace
window — measured from `opSetAt` (see [storage-and-metadata.md](../state/storage-and-metadata.md)) —
has elapsed. The grace is well past a normal in-flight bring-up, so a legitimately-slow start is never
judged stuck.

For a stuck env it **records an error** so status derives `error` and the env is retained for the
operator to **Retry** — it deliberately does **not** auto-re-drive the bring-up. The operator's Retry
re-runs the existing bring-up, which the idempotent-apply fixes make safe to repeat (see
[imperative-client.md](../kubernetes/imperative-client.md)). One env's failure never aborts the pass.

A stuck **stop** (a pod ignoring graceful termination, leaving the env in `stopping`) is out of this
pass's scope — it acts only on bring-up ops (`create`/`start`). The operator clears such an env with
the force-**kill** action (a zero-grace pod deletion; see [operations.md](operations.md)) rather than
any automatic re-drive (slice 051, D111).

## Never false-positive a slow bring-up; never leave a sticky error (D131)

Two guards keep recovery from fighting a bring-up that is merely slow. First, `_is_stuck` also consults
the [lifecycle gate](gate.md)'s in-flight query (via `EnvironmentService.job_in_flight`) and **skips an
env whose bring-up is genuinely in flight** — *additional* to the 300s grace, not a replacement, so a
legitimately slow (>300s pre-pod) bring-up still holds the job slot and is never flagged `error`.
Second, a successful `_bring_up` **clears any recorded error** on completion, so an error a recovery
pass recorded can never outlive a now-Ready pod (a recovered env that finishes converges `running`, not
`error`). The clear is gated on there being an error to clear, so the happy path adds no metadata write.

## Interrupted delete is resumed (D131)

An `op=delete` found on disk is an interrupted teardown — a process death mid-delete, and every deploy
restarts the controller. Recovery **resumes** it: `recover_stuck` re-submits the teardown (idempotent,
404-tolerant), so the objects and the LB IP are freed and the folder removed without operator action.
This extends the detect-not-re-drive rule (D2) to delete: a delete is genuinely completable by replaying
the same teardown, whereas a stuck bring-up needs the operator's judgement. The resume is not
grace-gated (an on-disk delete is already interrupted, not in-flight); it skips an env whose teardown is
already running (the gate's in-flight query), so it is idempotent across the 60s loop.

## Durable teardown + the orphan-folder sweep (D131)

Teardown is hardened so an interrupted one is always recoverable. It runs holding the env's job slot (so
no bring-up re-applies underneath it), **waits for the pod to be actually gone** before removing the
folder (the worker's SIGTERM handler may still be writing `state/` during the grace), and removes
`metadata.json` **last** — dropping the old `ignore_errors=True`, so a partial removal is a *recorded*
error with the env still resumable. A crash therefore always leaves either `metadata.json` (delete-resume
picks it up) or a metadata-less remnant. That remnant is the backstop `recover_stuck` also sweeps: a
cheap pass removes any env subtree carrying **no** `metadata.json`, once it is older than the same 300s
grace (measured off the subtree's directory mtime — no new tunable). The system subdir is excluded, and
the age-gate makes a false reap of a just-starting create impossible (its `metadata.json` is written
before the folder).

## When it runs

`RecoveryLoop` is a periodic daemon thread (the same shape as the watch watchdog: a stop Event, an
injected clock, a directly-callable tick for tests). A one-shot startup kick is wired into the app
lifespan **after** the watch warms the cache, so a pre-warm pass can never mass-error healthy running
envs; the periodic loop then takes over (see [wiring.md](../architecture/wiring.md)).
