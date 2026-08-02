# Stuck bring-ups — no pod, long past grace

An env's status is a pure function of its recorded op plus its live pod
([status-derivation.md](../state/status-derivation.md)), so a bring-up whose *process* died between
the object-apply and the pod-create ([operations.md](operations.md)) leaves an env with **no pod and
no recorded error**, re-deriving `provisioning`/`starting` forever with nothing to rescue it.
`recovery.py` is the periodic backstop that ends that shape. A pod that went away *after* the
controller observed it alive is the other incident: [departure.md](departure.md).

## Detect and record; never auto-re-drive (D2)

`RecoveryService.recover_stuck` walks **every env folder on the share**, not only cached envs — a
create interrupted before its Service existed is on disk but was never seen by the watch. An env is
**stuck** iff all of: its op is a bring-up op (`BRINGUP_OPS` — `create`/`start`), it holds no
`error`-severity issue (`has_error`, never "the list is non-empty" — a warning is not a failure),
the live cache shows no pod, `GRACE` (300 s, measured from `opSetAt`) has elapsed, and no bring-up
is in flight for it. The grace exists because the pass only ever sees an **absence**, and "no pod
right now" is exactly what a bring-up in progress looks like: it separates *not yet* from *never*,
and is set well past an ordinary bring-up so the pass is a backstop, not a race with the happy path.
It costs a departure nothing — an env that has been up a while carries an old `opSetAt` and is past
grace the instant its pod goes.

For such an env the pass **records an error, and stops there**. It never re-drives the bring-up: the
env derives `error`, is retained, and the operator's Retry re-runs the same bring-up — safe to
repeat because every apply on that path is idempotent
([imperative-client.md](../kubernetes/imperative-client.md)). One env's failure never aborts the
pass, and a stuck **stop** is out of scope entirely: a pod ignoring graceful termination leaves the
env in `stopping`, which only the operator's zero-grace Kill (D111) clears
([operations.md](operations.md)).

**Which error it records is the marker's call** — present ⇒ the pod was observed alive under this
very op and is gone now, so the pass records the *departure* error (literally
`departure.departure_error`, the one definition of that text); absent ⇒ it asserts no cause. The
rule and its honesty discipline are [departure.md](departure.md). That branch is the **only** backstop
for the departure the live detector structurally cannot see: a pod that vanished while the controller
was down. No `DELETED` is ever delivered for it, and the startup warm-up fires no change hook — it
baselines instead. A departure missed through a *stream gap* is not in that class: the reconnect
replay drives every durably-known env and not only the cached ones, so a port-less env (no Service,
absent from `LiveCache.env_ids()`) is revisited there too ([watch.md](../state/watch.md)).

The pass **stamps before it judges** — it is the marker's second observation point and its startup
backfill ([pod-alive-marker.md](../state/pod-alive-marker.md)) — and that ordering is safe because a
stamped env has a live pod and is therefore not stuck: the judgement always reads the marker as it
stood before the pass.

## Don't fight a slow bring-up; never leave a sticky error

The in-flight guard is *additional* to the grace, and defence-in-depth rather than a guarantee: the
job slot is taken on the **worker** thread ([gate.md](gate.md)), so it covers a bring-up a pool
thread has picked up — a legitimately slow clone holds the slot for its whole run and is never
flagged — and covers **nothing** for one still queued behind the bring-up workers
([startup-and-daemons.md](../architecture/startup-and-daemons.md)), which reports nothing in flight
for an unbounded time while `opSetAt` was stamped at *submit*. Such an env sails past the grace and
is judged stuck.

That is deliberate, because the guard that actually closes the shape is the **success-side clear**:
a bring-up drops the stored `error` entries when it lands, so an error recorded while it sat in the
queue cannot outlive the pod it was wrong about, and the env converges `running`
([storage-and-metadata.md](../state/storage-and-metadata.md)). It is also why the marker-absent text
claims no bring-up state at all. Telling an operator *as fact* that nothing is running for their
environment while their cold clone sits in the queue is the same class of lie as naming a cause the
pass never established.

## An interrupted delete is resumed (D131)

An `op=delete` found on disk is an interrupted teardown — a process death mid-delete, and every
deploy restarts the controller. The pass **resumes** it (`EnvironmentService.resume_delete`), so the
objects and the LB IP are freed and the folder removed with no operator action. That extends D2 to
delete rather than contradicting it: a delete is completable by replaying the same teardown, where a
stuck bring-up needs the operator's judgement. The resume is not grace-gated (an on-disk delete is
already interrupted, not in flight) and skips an env whose teardown is already running, so it is
idempotent across every tick.

## Durable teardown, and the orphan-folder sweep (D131)

Teardown is ordered so an interrupted one is always recoverable. It holds the env's job slot (no
bring-up re-applies underneath it), **waits for the pod to actually be gone** before touching the
folder — the worker's SIGTERM handler may still be writing `state/` through the termination grace,
so a wait timeout *raises* rather than proceeding — and removes `metadata.json` **last**, every
other child without `ignore_errors`, so a partial removal is a recorded error on a still-resumable
env.

A crash therefore always leaves exactly one of two things: `metadata.json`, which delete-resume
picks up, or a metadata-less remnant. The remnant is the sweep's — at the end of every pass, an env
subtree carrying no `metadata.json` and older than the same `GRACE` is removed. Age is measured off
the subtree's directory **mtime**, no new tunable, which makes a false reap of a just-starting
create impossible: its `metadata.json` is written before the folder. The candidate is the env-leaf
directory, so exactly `<slug>/envs/<hash>/` goes and never the `<slug>/` parent, its `repos/`
sibling, or `system/` ([storage-and-metadata.md](../state/storage-and-metadata.md)). One folder's
failure never aborts the sweep.

The tunnel reaper's own orphan sweep has to run **before** this one, or the folder removal destroys
the only copy of a tunnel identity — [tunnel-reservations.md](tunnel-reservations.md).

## The loop

`RecoveryLoop` is the standard periodic daemon: a stop Event, a daemon thread on `_stop.wait(TICK)`
(60 s), an injected clock, and a directly-callable tick for tests; a pass that raises never kills
the loop. Where its one-shot startup kick sits in the lifespan — and why it must run after the watch
has warmed the cache, or a pre-warm pass would mass-error every healthy running env — is
[startup-and-daemons.md](../architecture/startup-and-daemons.md).
