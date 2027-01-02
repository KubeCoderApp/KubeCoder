# The per-env lifecycle gate

The ordering primitive between the two halves of every mutating lifecycle op (D127). Each op is split
(see [operations.md](operations.md)): a synchronous validate + record half on the API thread, and an
async bring-up/teardown half on a shared `ThreadPoolExecutor`. Nothing keys the pool work to an
env-id, so two jobs for one env can land on two pool threads and race the synchronous half. `EnvGate`
(`env_gate.py`) is a small in-memory per-env-id registry, **owned by and private to**
`EnvironmentService` rather than a DI'd singleton, combining five primitives:

- a per-env **generation** counter — cooperative cancellation;
- a short per-env **critical-section lock** — makes the in-memory generation compare/bump atomic;
- a single per-env **job slot** — a mutex held for a whole async job, so at most one bring-up **or**
  teardown runs per env;
- a per-env **outstanding-job count** — bumped at submit on the API thread, dropped when the job
  releases the slot, so an env with nothing queued *and* nothing running reads **quiescent**;
- a per-env **file-op count** — the [env file routes'](../surfaces/env-files.md) writes and deletes
  in progress on the env's tree.

A registry lock guards only the dict find-or-create and prune. Every method takes it, looks the entry
up into a **local variable**, releases it, then works on that entry's own lock and slot — so one
env's in-flight job never serializes another env's gate ops behind the registry lock, the blocking
slot acquire never holds it, and a concurrent prune is benign because the in-flight job keeps
operating on the entry object it captured.

## Generation: cancel a bring-up without blocking

create/start/reset capture the env's generation at **submit** time (`gate.current`) and pass it to
`_bring_up`. stop/kill/delete bump it (`gate.supersede`) before their pod mutation. A bring-up
applies or creates an object only while its captured generation is still current, re-checking at the
four **safe points** of `SafePoint`:

1. **before the object-apply block** — if superseded, abort having applied nothing;
2. **while it waits for the env's address**, at every poll and once more as the wait ends — in a
   deployment without a DNS suffix alone, where the bring-up waits at all
   ([provisioning.md](provisioning.md#compose-and-apply)). If superseded, abort with the Service applied
   and nothing else, as any stopped env has one; a delete's teardown takes it;
3. **immediately before `create_pod`** — narrows the window between the decision and the pod existing;
4. **immediately after `create_pod`** — if superseded during the create, delete the pod it just made
   (the **compensating delete**), so no pod ever outlives a stop/delete.

The slow clone/manifest/chown region holds no lock and is cancellable only at safe point 1. That is
fine: the constraint is that **stop/kill return promptly**, not that a bring-up abandon a half-done
clone. Capturing the generation at submit rather than at job start means a supersede landing before
the job even runs still cancels it.

## The job slot: at most one async job per env

`_bring_up` and `_teardown` each run holding the env's job slot, so a teardown can never delete
objects a bring-up is mid-applying, and vice versa. A superseding **delete** bumps the generation
(the in-flight bring-up aborts at its next safe point) and its teardown then takes the freed slot and
reaps whatever the bring-up had already applied — no orphaned Secret/Service/RBAC/pod, and never a
running pod without a `metadata.json`. **stop/kill never touch the slot**: they take only the short
lock (a fast in-memory bump, one metadata write, one pod delete), so they never wait on the pool.
That is what keeps the force-**kill** escape hatch instant (D111) even against a slow in-flight
bring-up. The entry is pruned on a successful teardown (`discard`).

## File ops: the tree held against the controller's own work

A write or a delete through the env file routes holds the env's tree for its duration
(`EnvGate.file_op`, reached only through `EnvironmentService.hold_tree`). It is admitted only while
no job is outstanding — queued or running — and otherwise refused with `TreeBusy`, which the file
service answers as a `409 conflict`; admitted, it bumps the file-op count. A job that takes the slot
then waits, on a condition over the entry's short lock, until the count is back to zero before it
records itself in flight. So a bring-up's clones, a reset's wipe and a teardown's removal never
overlap a file op, in either order. A file op never touches the slot: file ops run concurrently with
one another and with stop/kill, and only those on one file take turns, on the file service's own
lock ([env-files.md § Writes and deletes](../surfaces/env-files.md#writes-and-deletes)). Reads take
no hold at all.

## Lock ordering: the gate's short lock is a leaf

Three lock families exist — the gate's short lock (per env), the gate's job slot (per env), and the
metadata/reconciler locks. The rule the code holds: **never call `reconcile`, a `MetadataStore`
write, `delete_pod`, or any k8s/IO while holding the gate's short lock**, which guards *only* the
in-memory generation compare/bump. `set_op`, the compensating delete and the stored-issue writes all
run outside it, and the safe-point hook fires with no lock held. The **job slot** is the exception to
the "no slow work under a lock" instinct: it is *meant* to be held across a whole bring-up or
teardown, and this rule does not apply to it.

The rule is **directional**. It bans taking the store lock (or any IO) under the gate's short lock.
The reverse — reading `job_in_flight` / `job_epoch` / `generation` while holding the store's per-env
lock, which the departure detector's write half and the bring-up error recorder's supersede check
both do ([issues-channel.md](../state/issues-channel.md)) — is safe **by construction**, because the
short lock is a **leaf**: it is held across nothing at all, so it can never be the waiting end of a
cycle. Keep it that way; the moment something slow runs under it, that guarantee is gone.

Because the generation bump (under the short lock) and the op write (after it) are deliberately not
one atomic step, a genuinely concurrent same-env start and stop have a few-instruction window in
which a bring-up could stay current under `op=stop`. This is an accepted residual: the generation is
the sole cancellation guard and *is* bumped atomically; the only production two-actor-same-env path
([restart](restart.md)) is a sequential stop→start, never concurrent; and closing it would
reintroduce a metadata write under the gate lock.

## What readers outside the gate get

The gate exposes three read-only queries, all through `EnvironmentService` — nothing outside it
touches `EnvGate` directly:

- **`job_in_flight`** — "is a job (and which kind) in flight for env X?" [The stuck-env
  pass](stuck-env.md) uses it to skip an env whose bring-up is *actually running* (a slow clone a
  pool thread has picked up holds the slot for its whole run, so it is not flagged `error`) and to
  make delete-resume idempotent across its loop. Note what it does **not** answer: the slot is taken
  on the **worker** thread, so a bring-up that has been *submitted* but is still queued reports
  nothing in flight, for an unbounded time. It is defence in depth, never a suppression argument on
  its own.
- **`job_pending`** — "is a job for env X still outstanding — queued or running?", the complement
  of the queued-window hole `job_in_flight` leaves, because the count is bumped by the submitting
  op itself. It is what an ① [`wait=ready|settled`](../../../docs/api/controller-api.md) anchors on:
  the wait on an op route may be satisfied only by state from the bring-up that call scheduled, and
  before that job runs the pre-call snapshot can already read `running` with `setupRunning` false —
  `restart`'s does, with the old pod merely terminating. The gate fires **`on_settled`** as the last
  outstanding job drops, which the reconciler carries to the env's state subscribers: the waiter has
  to re-read the gate then even when nothing was published after, or a predicate a job satisfied
  while it still held the slot would sit unanswered until the caller's budget expired.
- **`job_epoch`** — "how many jobs have **started** for env X?", monotonic and bumped on every slot
  acquire. The same question asked so that it survives *time passing*, which is what a caller
  deciding across slow work actually needs. `in_flight` is a **point-in-time** fact: a job can take
  the slot, mutate the env's pod and release it again entirely inside one caller's window, leaving
  `in_flight` reading `None` on both sides as if it had never run. Capture the epoch, re-read it
  before acting, and decline if it moved.

**Ask them in this order: `job_epoch` first, then `in_flight`.** The bump lands on the worker thread
as the slot is acquired, so a job that acquires *between* the two reads lands its bump ahead of a
later baseline — folding itself into that baseline and going unseen, leaving the caller comparing an
epoch that "never moved". Taken baseline-first the two answers cover **disjoint halves of the
timeline** and nothing falls between them: a job already holding the slot is reported by
`in_flight`; a job that takes it at or after the baseline moves the epoch. A pruned entry restarts
the count at 0, so a reader holding a higher epoch sees a *different* value and declines — and by
then the env's `metadata.json` is gone, so every writer is already a no-op.

The [departure detector](departure.md) is the caller that needs both — it consults the gate and then
takes a 30 s-bounded apiserver read before writing. A future reader that acts on `in_flight` across
anything slow must take the epoch too, in that order; one that acts on it immediately, on its own
thread with no IO in between, does not.

## Testing seams

The gate is inert under the tests' synchronous `InlineExecutor` — a plain create's bring-up captures
the current generation and runs to completion with no supersede — so the interleavings are exercised
through three seams: an injectable **safe-point hook** fires a competing op at a chosen safe point on
the same thread; a real small `ThreadPoolExecutor` plus a `threading.Event` drives the genuinely
concurrent cases (delete-during-bring-up, kill-non-blocking, job-slot mutual exclusion, double-start
serialization); and the generation and in-flight set are observable for direct assertions.
