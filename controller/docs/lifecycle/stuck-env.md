# An env with no pod, long past grace

An env's status is a pure function of its recorded op plus its live pod
([status-derivation.md](../state/status-derivation.md)), so a bring-up whose *process* died between
the object-apply and the pod-create ([operations.md](operations.md)) leaves an env with **no pod and
no recorded error**, re-deriving `provisioning`/`starting` forever with nothing to rescue it. An env
whose pod went away while the controller was down settles into the same shape, from the other
direction: nothing was watching, so nothing was recorded. `stuck_env.py` is the periodic backstop
that ends both. A pod that goes away while the controller *is* watching belongs to the live detector
instead, and reaches here only where that detector deliberately records nothing — the eviction
Kubernetes itself explains ([departure.md](departure.md)).

## Which envs the pass picks up

`StuckEnvService.run_pass` walks **every env folder on the share**, not only cached envs — a
create interrupted before its Service existed is on disk but was never seen by the watch. An env is
**stuck** iff all of: its op is a bring-up op (`BRINGUP_OPS` — `create`/`start`), it holds no
`error`-severity issue (`has_error`, never "the list is non-empty" — a warning is not a failure),
the live cache shows no pod, `GRACE` (300 s, measured from `opSetAt`) has elapsed, and no bring-up
is in flight for it. The grace exists because the pass only ever sees an **absence**, and "no pod
right now" is exactly what a bring-up in progress looks like: it separates *not yet* from *never*,
and is set well past an ordinary bring-up so the pass is a backstop, not a race with the happy path.
It costs a departure nothing — an env that has been up a while carries an old `opSetAt` and is past
grace the instant its pod goes.

Everything else falls out of those five and needs no gate of its own: a **stopped** env is under
`op=stop`, an env already in `error` holds the entry, and the poison-record repair's stand-in record
carries its own ([metadata-repair.md](../state/metadata-repair.md)). One env's failure never aborts
the pass, and a stuck **stop** is out of scope entirely: a pod ignoring graceful termination leaves
the env in `stopping`, which only the operator's zero-grace Kill (D111) clears
([operations.md](operations.md)).

**A signalled process runs no pass at all.** Once this controller has been sent SIGTERM the whole
pass stands down for the rest of that process's life (`shutdown.py`) — bring-back, the two backfills,
the interrupted-delete resume and the orphan sweep alike. An outgoing controller must drive nothing:
on a node drain it is being taken down by the very event that removed the pods, and a start it issues
clears the marker, is admitted, and is then killed mid-bring-up as the executor shuts down — handing
the replacement a fresh grace window and a no-cause error on an env it would otherwise have brought
straight back. The replacement's own one-shot boot pass, which runs before its socket opens, is what
picks the work up ([startup-and-daemons.md](../architecture/startup-and-daemons.md)).

What the pass then does is **the marker's call**, and the two branches are opposite actions.

## The env that was up is started again (D215)

**Marker present** ⇒ the controller observed this env's pod alive under the op it is *still* under,
the pod is gone now, and no error was recorded for it. Two shapes reach that, and the scheduled node
drain is both of them. **One** the live detector structurally cannot see: a pod that vanished while
the controller was down, for which no `DELETED` is ever delivered. **The other** it sees and
deliberately says nothing about: a pod the Eviction API took, classified as planned, with the marker
and the op left standing for exactly this pass ([departure.md](departure.md)). For the first, the
boot does drive the change hook, off the synthetic `ADDED` re-delivering a port-ful one's surviving
Service, but the detector takes no verdict off that burst at
all ([departure.md](departure.md), gate 0) — which is what leaves this pass the sole decider on boot,
and is why the lifespan arms the detector only once this pass has returned
([startup-and-daemons.md](../architecture/startup-and-daemons.md)). (A departure
missed through a *stream gap* is not in that class: the reconnect replay drives every durably-known
env and not only the cached ones, so a port-less env — no Service, absent from `LiveCache.env_ids()`
— is revisited there too, [watch.md](../state/watch.md).)

For such an env the pass records nothing and **starts it again** (`EnvironmentService.start`). What
survives a drain either way is the marker, which every env that was up carries, and those envs come
back with no operator action.

**Exactly one attempt, and nothing holds a count.** `set_op` is the marker's one clearer
([pod-alive-marker.md](../state/pod-alive-marker.md)), so issuing the start erases the very evidence
that selected the env: a bring-up that then dies leaves it pod-less and marker-**absent**, and the
next tick records the no-cause error rather than starting it again. No counter, ledger or
attempted-at field holds that rule — it falls out of the marker's existing semantics. A *later*
incident stamps the marker afresh once a pod comes up, and is its own attempt.

Nothing else about the env is relaxed. `start()` re-checks admission, so the environment cap decides
whether it may run exactly as it decides for the operator's own Start
([admission.md](admission.md)); the start is **submitted, not awaited**, which is what keeps the
branch as cheap as the walk that found it. And the branch is deliberately **not** gated to the
startup kick: it fires only for a departure the live detector could not see, so a first-pass-only
gate would buy nothing and would leave exactly those rare misses errored on a tick a minute later.

**A start that cannot be issued is recorded, never left silent.** `start()` raises a refused
admission before it touches the record, and the store and the apiserver can fail too. A pod-less env
under a bring-up op with **no** recorded error is one this same pass picks up again next tick, and
one whose card says nothing — so the failure is written as the bring-up op and the error *together*
under the store's per-env lock, the shape
[upgrade-roll-failures.md](upgrade-roll-failures.md) settled: status then derives `error` and the
reconciler publishes it, which is what sends the operator the bot's loud failed alert. That entry is the one text the pass may write saying
KubeCoder **tried**, because it is written in the same call stack as the attempt. It names the
refusal's own cause ([errors.md](../architecture/errors.md)) and asks for a Start once that is
cleared rather than a Retry — a retry is precisely what just happened.

**A pod that comes back and then goes away again is not this branch's** — the live detector sees that
one and decides it (D154), erroring it within seconds and re-driving nothing. Unless Kubernetes
explains the departure, in which case the detector records nothing and the env arrives back here
marked and error-free — on the first tick past the grace window, which its restart's own `opSetAt`
started over, exactly as any other planned eviction does.

## Nothing was ever seen: claim no cause

**Marker absent** ⇒ nothing ever observed a pod under this op, and four histories produce that shape:
the bring-up never got a pod; the pod departed before this controller ever saw it alive, so nothing
could stamp the marker; the bring-up **has not run yet**, still queued behind the bring-up workers
past the grace window; or the branch above started this env once and that bring-up was lost too,
which cleared the marker on the way and left nothing to say so.

The pass cannot tell them apart, so it records an error asserting **no cause**: what the text states
is what the pass establishes — no pod, and a `create`/`start` set more than the grace window ago —
plus those possibilities and the action. The env derives `error`, is retained, and the operator's
Retry re-runs the same bring-up, safe to repeat because every apply on that path is idempotent
([imperative-client.md](../kubernetes/imperative-client.md)). The honesty discipline that text obeys
is [departure.md](departure.md)'s, and it is deliberately **not** weakened to mention an attempt now
that the fourth history exists: for that env the pass genuinely cannot know one was made, and saying
so would be the same unestablished claim.

The pass **stamps before it judges** — it is the second observation point and the startup backfill
for both durable pod facts, the [pod-alive marker](../state/pod-alive-marker.md) and the
[last-Ready restart watermark](../state/ready-watermark.md) — and that ordering is safe because a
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
objects and the LB IP are freed and the folder removed with no operator action: a delete is
completable by replaying the same teardown, whatever the pass can or cannot establish about why it
stopped. The resume is not grace-gated (an on-disk delete is already interrupted, not in flight) and
skips an env whose teardown is already running, so it is idempotent across every tick.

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

`StuckEnvLoop` is the standard periodic daemon: a stop Event, a daemon thread on `_stop.wait(TICK)`
(60 s), an injected clock, and a directly-callable tick for tests; a pass that raises never kills
the loop. Where its one-shot startup kick sits in the lifespan — and why it must run after the watch
has warmed the cache, or a pre-warm pass would mass-error every healthy running env — is
[startup-and-daemons.md](../architecture/startup-and-daemons.md).
