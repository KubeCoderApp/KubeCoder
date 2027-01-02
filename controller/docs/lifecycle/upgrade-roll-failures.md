# When an env cannot be rolled

The invariant [the upgrade roll](upgrade-roll.md) leaves behind: **no env is left *quietly* running
a pod the pass found behind** — stamped with an older or absent deployment id, or started with
another value of a secret than the cluster holds now. Every env the pass rolls has either been
driven onto a new pod or carries a recorded error under a bring-up op, so it derives `error` and the
operator was told; the two kinds of env it declines to roll at all are each warned about by name
([below](#the-bounded-conditions-all-loud-when-they-fail)). Worst case is an env that is **loudly
reported**, never one silently serving a stale worker. A secret the pass cannot compare is no
finding: the env stays up, with a warning of its own
([secret-checksums.md](../kubernetes/secret-checksums.md#what-the-pass-takes-for-a-change)). The
roll is tear-down-first — `stop()` has destroyed the pod by the time `start()` runs — so a failure
between the two steps must leave the env neither of those things.

## The escalation, and the two recorded failures

| Failure | What it would leave behind | What the roll does |
| --- | --- | --- |
| **The graceful delete fails** (a non-404 error out of `stop()`) | `op=stop` recorded and the live pod still there → the env wedges in `stopping` with the stale worker running, and the stuck-env pass deliberately never re-drives a stuck stop ([stuck-env.md](stuck-env.md)) | **Escalate to the force-Kill path** — `EnvironmentService.kill()`, D111's zero-grace escape hatch, which exists for exactly this wedge ([operations.md](operations.md)). If it clears the pod the roll continues to `start()`. If it **also** fails, record the failure |
| **`start()` is refused or raises** — most plausibly the admission 409, and *the deploy that lowers `maxEnvironments` is exactly the deploy that fires the roll* ([admission.md](admission.md)) | the pod is **gone** and `op=stop` stands → the env derives a silent `stopped`, indistinguishable from an operator `/stop`, with no notification at all | **Record the failure** — never a silent `stopped` |

Both ops record their op before touching the pod, so the escalation is a **commanded** departure
exactly as the plain stop is ([departure.md](departure.md)).

## At the cap, a refusal takes the rest of the pass with it

The pass answers alike for every env it walks. A torn-down pod is **Terminating for its whole grace
period** while the pass reaches the next env in milliseconds, and a terminating pod still [occupies
its slot](admission.md#a-slot-is-held-by-a-counting-status-or-a-pod-d209); each env's own check
excludes only its own slot (`check_admission(env=…)`, inside `start()`). So the count the gate
answers for env N+1 is the count it answered for env N, and **the first refusal on a node at its cap
refuses every counted env behind it** — each torn down and left in `error` under a bring-up op with
its own loud event, awaiting a manual Start. A capacity-exempt env is the one the cap never refuses:
it holds no slot, so the pass restarts it wherever in the walk it falls
([admission.md](admission.md#a-capacity-exempt-env-holds-no-slot-d290)). A cap lowered below the
node's env count therefore takes the whole pass, not the `running − limit` envs a per-env accounting
would suggest. A deploy that leaves the node with no cap at all rather than a lower one refuses the
same way (D140), for every env the pass tries to restart.

A node the pass would otherwise fit through can refuse too: an env the roll never touches — an
`error` env with a Failed corpse, a `stopping` env whose pod is still terminating — holds a slot the
status-only count released. That is the fail-closed union working as ruled rather than a regression,
and no bypass lets the roll bank on a slot the node does not have. Down and loud beats stale and
silent: the admission 409 names the node and, at the cap, the counts, so the log says exactly why,
and the refusal lands on the recorded-failure path below rather than on a silent `stopped`.

## "Record the failure" means a bring-up op *plus* the error

This is the one trap. `derive_status` consults the recorded error **only** under a bring-up op —
with `op=stop` it answers `stopping`/`stopped` *before* the error is ever read
([status-derivation.md](../state/status-derivation.md)), so an error recorded under `op=stop` would
be invisible and the env would read as a plain, silent `stopped`. The failure path therefore writes
`op=start` — the honest marker, since the env's *desired* state is running — **and** the error, as
one unit under the store's per-env lock, then reconciles, so the env derives `error` and the
reconciler publishes it, which is what sends the operator the bot's loud failed alert.

**And it does not reach for `start()` to get to a bring-up op.** `start()` clears the error,
re-checks admission and submits a bring-up which, against a still-alive stale pod, hits
`create_pod`'s live-pod no-op and converges the env back to `running` **with the stale worker** —
precisely the lie this posture forbids. The failure is recorded straight on the store.

The message is honest and actionable: it names what the restart was for — a new KubeCoder version,
or a changed secret — and the cause, and for the un-deletable pod it says the escape hatch is **Kill
then Start**, because a bare Start cannot replace a live same-named pod. Both details are kept short
enough to leave a capped cause room inside the 400 rendered characters the bot's card gives an issue
detail; where an entry overruns anyway, the cut for that field keeps its closing sentence
([length-budgets.md](../../../bot/docs/ux/length-budgets.md)). **The cause is a summary, never a
dump** (`errors.cause_text`) — the instruction sits *behind* the cause, so nothing may push it out
of view. Two exception classes contribute words of their own, both collapsed to one line and capped
(`CAUSE_CAP`): a Kubernetes `ApiException`, whose `__str__` is a transport dump of headers and body,
is reduced to the parts that identify it — **status, reason, and the `Status` response body's
`message`** where the body is one. That message is usually the only text telling one `500` from
another (*"etcd is unavailable: context deadline exceeded"*), and it rides *behind* the status and
reason, so it is what the cap cuts and they always survive whole. A body that is not a `Status` — a
proxy's HTML page, a failure carrying no body at all, a `Status` with no `message` — adds nothing
and leaves the line as it was. A `ProblemException` contributes its own title, prose the controller
already wrote for the operator, which is what a refused start exists to embed. **Anything else
contributes no text at all** — an internal fault's `str` is an implementation repr naming nothing
the operator can act on, so the card gets one fixed clause pointing at the controller log, and the
arms that swallow their exception log the traceback there with `exc_info`.

The stuck-env pass and the departure detector stay quiet on all of it: a recorded error latches the
detector's error gate, and the stuck predicate requires that the env hold no `error`-severity entry.

## The bounded conditions, all loud when they fail

The first two are gates that decline an env rather than roll it, each leaving a live pod that is
behind: on the previous deployment's worker, or on the old value of a secret. They are recorded
identically: a per-env **warning** naming the env, what it is still running, what shows that and the
operator's action, plus its own `LEFT STALE` term in the summary line, deliberately kept **out** of
the skipped total so neither can be absorbed into `already current`.

**1 — no env had an async job in flight when the pass ran** (gate 3). Such an env is skipped, and if
it was behind it still is when the pass returns. Its warning names Stop, then Start, once the job
finishes. For an env left on an old secret that log line is the only word of it, since the card's
stale-worker warning reads the deployment stamp alone
([issues-channel.md](../state/issues-channel.md#live-producers)). What reaches such an env is the open
socket: the pass runs behind the bind, so a mutating surface-① op can take an env's job slot ahead of
the walk.

**2 — no env's record is the poison-record repair's stand-in** (gate 5,
[metadata-repair.md](../state/metadata-repair.md)). Such an env reads `error` and its fault was
announced by the repair, so it satisfies the invariant's letter — recorded error, bring-up op, the
operator told — but unlike every other recorded failure here its **pod is still up**, and the roll
must leave it that way: the record names no repository to re-drive from. Its warning says so and
names the two real remedies, repair the record on the share and Start it, or delete the env. The
stale-worker warning on the card does not cover this one: that entry is gated on `running` and this
env derives `error` ([issues-channel.md](../state/issues-channel.md)).

**3 — the metadata store is writable.** The invariant is bought with a *recorded* error, and a store
that cannot be written records nothing, for this pass or any other. Where such a write fails decides
what is left, because the per-env lock makes the two writes serialised, not atomic: `set_op` landed
but `append_issue` did not leaves `op=start` with no new error, which the stuck-env pass rescues if
the env settles pod-less and holds no older error; `set_op` did not land leaves `op=stop`, which
nothing ever revisits. The worst cell is the triple fault — graceful delete failed, force-Kill
failed, store write failed — leaving an env reading `running` on the pod the roll was to replace.
The op is written first precisely so the common pod-gone leg stays rescuable at all.

There is no posture that repairs a broken store, so what the roll owes here is **one loud line**, and
it emits it — naming the env, that the failure is unrecorded (on no card, reaching no operator),
what the env is left in, and that Kill + Start is the recovery once the store is healthy.

**That line reads the record back; it never reconstructs it.** `_unrecorded_state` fetches the env's
`metadata.json` *after* the failed write and classifies the pod through the one `pod_liveness`
predicate — so a pod the delete *marked* before the call failed is reported as terminating, not as a
worker still serving traffic. Where the line names a status it is the same
`derive_status(op, pod, watermark, errored=…)` every other reader answers from — and it names one **only where
the env keeps it**. A live un-deletable pod, a corpse and a pod-less env each hold the reading the
line quotes for as long as the operator takes to get to the card. A *terminating* pod does not: it
is still a present pod to `derive_status`, so a status word there would name what the dying pod
projects for the time it takes to go, inside a sentence whose every other clause is about where the
env settles. That cell names the pod and the settling instead, and no status at all. *Who* will
revisit the env is answered against the stuck-env pass's actual predicate
and on where the env **settles** rather than what it holds this instant: a terminating pod settles
pod-less and that env self-heals; a corpse does not, and neither does an env holding an older error.
Both directions are lies worth avoiding — promising a rescue that never comes, and telling an
operator "nothing but you will bring it back" about an env the stuck-env pass flags minutes later.

## Containment means contained *and* recorded

One env's failure is logged and the pass moves on — and a pass-level failure must never take the
controller down either: the pass runs as a background task the lifespan joins only at teardown, so
the backstop logs it there rather than raising into a shutdown — but the two failures that can leave
an env half-rolled are always
recorded on the env. The pass's catch-all is a **backstop**, not a proof of innocence: most
exceptions reaching it were thrown before any mutation, but an env can reach it with its pod already
gone, because the failure recording reconciles outside its own guard. The one leg that leaves an env
half-rolled with nothing recorded is caught where it happens and says so in its own loud line.
