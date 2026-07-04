# The per-env lifecycle gate

Every mutating lifecycle op is split (see [operations.md](operations.md)): a synchronous validate +
record half on the API thread, and an async bring-up/teardown half on a shared `ThreadPoolExecutor`.
Nothing keys the pool work to an env-id, so two jobs for one env can land on two pool threads and race
the synchronous half. The **lifecycle gate** (`env_gate.py`, D127) is the ordering primitive between
the two halves — a small in-memory per-env-id registry, **owned by and private to** `EnvironmentService`
(not a DI'd singleton). It combines three primitives (the approved Option D):

- a per-env **generation** counter — cooperative cancellation;
- a short per-env **critical-section lock** — makes the in-memory generation compare/bump atomic;
- a single per-env **job slot** — a mutex held for a whole async job, so at most one bring-up **or**
  teardown runs per env.

## Generation: cancel a bring-up without blocking

create/start/reset capture the env's generation at **submit** time (`gate.current`) and pass it to
`_bring_up`. stop/kill/delete bump it (`gate.supersede`) before their pod mutation. A bring-up applies
or creates an object only while its captured generation is still current, re-checking at exactly three
**safe points**:

1. **before the object-apply block** — if superseded, abort having applied nothing;
2. **immediately before `create_pod`** — narrows the window between the decision and the pod existing;
3. **immediately after `create_pod`** — if superseded during the create, delete the pod it just made
   (the **compensating delete**), so no pod ever outlives a stop/delete.

The slow clone/manifest/chown region holds no lock and is cancellable only at safe point 1; that is
fine, because the constraint is that **stop/kill return promptly**, not that a bring-up abandon a
half-done clone. Capturing the generation at submit (not at job start) means a supersede that lands
before the job even runs still cancels it.

## The job slot: at most one async job per env

`_bring_up` and `_teardown` each run holding the env's job slot, so a teardown can never delete objects
a bring-up is mid-applying, and vice-versa. A superseding **delete** bumps the generation (the in-flight
bring-up aborts at its next safe point) and its teardown then takes the freed slot and reaps whatever the
bring-up had already applied — no orphaned Secret/Service/RBAC/pod, and never a running pod without a
`metadata.json`. **stop/kill never touch the slot** — they take only the short lock (a fast in-memory
bump + one metadata write + one pod delete), so they never wait on the pool. This is what keeps the
force-**kill** escape hatch instant (D111) even against a slow in-flight bring-up.

## The §6.6 lock-ordering rule

Three lock families exist: the gate's short lock (per env), the gate's job slot (per env), and the
pre-existing metadata / reconciler locks. The rule the code holds: **never call `reconcile`, a
`MetadataStore` write, `delete_pod`, or any k8s/IO while holding the gate's short lock** — that lock
guards *only* the in-memory generation compare/bump. `set_op`, `reconcile`, the compensating delete, and
`clear_error` all run outside it; the safe-point hook fires with no lock held. The **job slot** is the
exception to the "no slow work under a lock" instinct: it is *meant* to be held across the whole
bring-up/teardown, and §6.6 does not apply to it.

Because the generation bump (under the short lock) and the op write (after it) are deliberately not one
atomic step, a genuinely-concurrent same-env start and stop have a few-instruction window in which a
bring-up could stay current under `op=stop`. This is an accepted residual: the generation is the sole
cancellation guard and *is* bumped atomically; the only production two-actor-same-env path (the sync
full-restart) is sequential stop→start, never concurrent; and closing it would reintroduce a
metadata-write-under-the-gate-lock. It is strictly better than the pre-gate behaviour, where a
stop-during-bring-up was fully broken.

## What recovery reads

The gate exposes one read-only query — "is a job (and which kind) in flight for env X?" — that
`RecoveryService` is handed (via `EnvironmentService.job_in_flight`). Recovery uses it to skip an env
whose bring-up is genuinely in flight (so a legitimately slow bring-up is never flagged `error`) and to
make delete-resume idempotent across its 60s loop. See [recovery.md](recovery.md).

## Testing seams

The gate is inert under the tests' synchronous `InlineExecutor` (a plain create's bring-up captures the
current generation and runs to completion with no supersede), so the interleavings are exercised through
three named seams: an injectable **safe-point hook** fires a competing op at a chosen safe point on the
same thread (seam 1); a real small `ThreadPoolExecutor` + `threading.Event` drives the genuinely-
concurrent cases — delete-during-bring-up, kill-non-blocking, job-slot mutual exclusion, double-start
serialization (seam 2); and the generation + in-flight set are observable for direct assertions (seam 3).
Entries are created lazily and pruned on a successful teardown (`discard`).
