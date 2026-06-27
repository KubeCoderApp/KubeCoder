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

## When it runs

`RecoveryLoop` is a periodic daemon thread (the same shape as the watch watchdog: a stop Event, an
injected clock, a directly-callable tick for tests). A one-shot startup kick is wired into the app
lifespan **after** the watch warms the cache, so a pre-warm pass can never mass-error healthy running
envs; the periodic loop then takes over (see [wiring.md](../architecture/wiring.md)).
