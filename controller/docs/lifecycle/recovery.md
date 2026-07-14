# Recovery — uncommanded pod departures and stuck bring-ups

Env pods are **imperative**: nothing in Kubernetes recreates one, and nothing in the controller does
either. So when an env loses its pod, the controller has to notice, decide what happened, and say so.
Two failure shapes need that, and they are not the same shape:

- **an uncommanded departure** — the pod was **evicted / drained / deleted** and KubeCoder never asked
  for it. The env *had* a pod; now it does not. Caught in **seconds**, on the watch's change hook
  (`departure.py`, D154). Eviction has **two flavours**, and the other one leaves the pod *there*: a
  node-pressure eviction does not remove the object, it marks it `Failed` / `reason: Evicted`. Same
  hook, same gates, same read — a different message (**the corpse**, below).
- **a stuck bring-up** — the controller **process died** between the object-apply and the pod-create,
  so the env has objects, **no pod**, and no recorded error. It never had a pod. Caught by the periodic
  **recovery pass** (`recovery.py`, D2/D131), which is also the backstop for a **departure the detector
  could not see** — a pod that went away while the controller was down (no `DELETED` is ever delivered
  for it), or a port-less env (never revisited by the resync replay). The pass reads the marker to tell
  the two apart, and says so when it cannot.

Both end the same way — **record an error, notify, and wait for the operator**. Neither ever
auto-re-drives.

## The invariant both rest on: the pod-alive marker

> **The pod-alive marker means: *under the current op, the controller observed this env's pod
> **alive***.**
>
> **Alive** = the pod object is present, carries **no deletion timestamp**, and is **not in a failed
> phase**. (Pending and Running both count — a pod evicted before it ever went Ready still existed.)
>
> It is **set** on observing such a pod (`pod_alive.py`) and **cleared** by `MetadataStore.set_op` —
> and by nothing else.

It is a durable timestamp (`podAliveAt`) on `metadata.json`, because the fact it records cannot live
in the `LiveCache`: a controller restart erases that cache, and an env whose pod was evicted would
then look exactly like a bring-up that never had a pod. It records **observation**, not creation — so
it reaches envs that were already running long before the field existed (a controller deploy does not
restart env pods; the recovery pass backfills them on its startup kick).

**The rule every detector branch obeys:**

> **A detector branch — terminating pod, absent pod, failed pod — fires only when the marker is
> present, and only after an authoritative read confirms the pod is not alive *now*.**
>
> The marker says *"it was alive under this op"*. The read says *"it is not alive now"*. **The
> difference between those two facts is the incident** — and nothing else in the system is.

**The two exclusions are load-bearing.** A **terminating** pod never stamps the marker: after
`/stop` → `/start` (the routine full-sync restart — `start()` proceeds on a `stopping` env),
`set_op(start)` has cleared the marker while the *old* pod is still Terminating, and if the dying pod
could re-stamp it, the departure detector would latch a false error on **every** restart. A **failed**
pod never stamps it either: on a Retry against an evicted corpse, `set_op(start)` clears the marker
while the corpse is still present, and if the corpse could stamp it, the failed-pod recorder would
re-fire during the operator's own Retry.

**Why this closes every commanded removal, structurally.** Every commanded pod removal records its op
**first** — stop, kill, delete, and the compensating delete after a supersede all `set_op` before they
touch the pod — and `set_op` clears the marker. So after any commanded change the env holds **no
evidence** until a *new* pod is observed alive. There is no list of special cases to keep in sync, and
**no dependence on the bring-up job slot**: the slot is acquired on the *worker* thread, so a bring-up
that is merely *submitted* (queued behind four workers, while a cold clone runs for minutes) holds
**nothing** — for an unbounded time. A suppression argument that leaned on the slot would be false
exactly when it mattered. See [gate.md](gate.md).

### Every verdict is written back under the lock, against the op instance it was decided from

The invariant correlates **two facts in one record** — the op and the marker — so it is worth nothing
unless they are written together: `MetadataStore` serialises every read-modify-write **per env**. See
[storage-and-metadata.md](../state/storage-and-metadata.md).

That is necessary but not sufficient, and the gap is the same for **both** slice-082 writers. Each one
*decides* outside the lock — it has to, because deciding means taking a **k8s confirming read**, and
the store lock is never held across a network call (the §6.6 lock-ordering rule) — and then *writes*
inside it. The record is mutable for that entire round trip, and the watch runs **two** threads that
both enter the hook for the same env while the API thread mutates it. A bare read-then-later-write is
a **check-then-act**, and it is not hypothetical: it lets a routine Stop be recorded as an eviction.

So each writer captures the **op instance** — the op *and* its `opSetAt`, i.e. **which recording** of
the op the record is running (`EnvMetadata.op_instance`) — before it decides, and re-reads and
re-validates against that instance **inside** the lock, immediately before writing:

- the **marker's stamp** declines evidence about a pod belonging to a superseded bring-up
  (`pod_alive.py`);
- the **departure detector** declines a "the pod is gone" verdict about a pod the operator has
  already Retried past (`departure.py`).

The op's *value* is not enough — a `/stop` → `/start` returns it to `start`, and a Retry re-stamps the
marker, so a value-only re-check sees every gate satisfied again and records a departure on an env
that is running *right now*. Only the instance distinguishes "this op" from "the next recording of the
same op". Two ordering facts make it airtight: `set_op` refreshes `opSetAt` on every call (so no two
recordings share an instance), and every commanded removal records its op **before** it touches the
pod (so a read that finds the pod gone necessarily ran *after* the op write it must not overwrite).

## Uncommanded departure: fast, honest, never re-driven (D154)

The detector runs on the watch's composed change hook, **ahead of the reconciler** — which is what
makes the transition `running → error` in **one step**. It used to be `running → starting` (a pod-less
bring-up op is a *pending* status — see [status-derivation.md](../state/status-derivation.md)), then
five or six minutes of limbo, then an error claiming *"the controller restarted mid-bring-up"* —
untrue for an env that had been running for weeks. Now the recorded error is in place *before* the
reconcile re-derives status, and a recorded error wins over the pod, so the flicker cannot happen even
while the terminating pod is still present.

**The gates, cheapest and most decisive first:**

1. **the cache** — the `LiveCache` does not show an alive pod. A healthy running env stops here, on
   every event, at zero IO cost.
2. **the record** (one read: op, error and marker together) — a bring-up op, no error recorded yet
   (the error is a **latch**: once written, every later event is a no-op), and **the marker present**.
   This gate comes **before** the read, which is what keeps an interrupted or not-yet-started bring-up
   — pod-less, error-less, and hit on *every* hook entry — from reading the apiserver at all.
3. **the job slot** — defence-in-depth, *except* in one place (below), where it is the whole
   suppressor. Asked **twice**, because one question is not enough: `in_flight` answers *"is a
   bring-up running right now"*, a point-in-time fact and therefore worthless to a decision that
   spans a network call — so the gate's **job epoch** (`EnvGate.job_epoch`, *"how many jobs have
   started for this env"*) is captured with it and re-checked at the write. A bring-up that starts,
   mutates the pod and finishes *entirely inside* the confirming read would otherwise leave
   `in_flight` reading `None` on both sides of its own window, as if it had never run.

   **The epoch baseline is read *before* `in_flight`, and the order is the mechanism.** The bump
   happens on the worker thread as the slot is acquired, so a bring-up that acquires *between* the
   two reads would land its bump ahead of a later baseline — folding itself into the baseline and
   going unseen, so the write half compares an epoch that "never moved". Read in this order the two
   answers cover **disjoint halves of the timeline** and nothing falls between them: a job already
   holding the slot is reported by `in_flight`; a job that takes it at or after the baseline moves
   the epoch. (Which is also why the write half does not re-ask `in_flight`: a job running at write
   time either was running at gate 3 — and we returned — or started after the baseline, and moved
   the epoch.)
4. **the confirming read** — one `get_pod`, authoritative and rare.

**Why a cache observation is never enough.** The `LiveCache` is lossy by construction (see
[watch.md](../state/watch.md)): `set_pod(env_id, None)` **pops** the slot, so on a `DELETED` the cache
*always* reads pod-absent — including for a pod that has already been replaced; `replace_pods` swaps
the whole map on any relist, and the pods and services threads relist **independently**, so a
services-thread reconnect can momentarily wipe a live env's pod entry; and the watch thread processes
events serially, so a stale snapshot can be handled long after the world moved on. The cache is
therefore only the **trigger**. One `get_pod` — normalised through the same `live_pod_from_obj`
extraction the watch uses and classified by the same one `pod_liveness` predicate (`pod_alive.pod_now`
— one seam, so the marker and the detector can never disagree about what the cluster says) — converts
*"the cache suggests trouble"* into *"the cluster confirms it"*, as of the point of decision:

| the authoritative pod is… | outcome |
| --- | --- |
| **alive** | do not fire — healthy, or freshly recreated. This is what neutralises every lossy-cache shape. |
| **terminating** | **record the departure** — caught while the pod is still there to prove it existed. |
| **absent** | **record the departure** — the pod is genuinely gone. |
| **failed** | **record the eviction** — a corpse is *present*, so it did not depart, but it is dead for good: name what happened, in the corpse's own words (below). |
| read failed / timed out | **do nothing** — never latch on an unknown. The next hook entry retries. |

**Error and notify, at once; never auto-re-drive.** The env reaches `error` within seconds and the
operator re-drives with the Retry/Start they already have. The **notification is the existing
`environment.error` event** — already the only *loud* Telegram event (D107) — so there is no new event
type, no wire-contract change and no bot change (see [events.md](../surfaces/events.md)). Auto-re-drive
was considered and **rejected**: an API eviction and a manual `kubectl delete pod` are
indistinguishable at the watch, so re-driving would fight a deliberate delete and thrash against a
pressured node. For the same reason **no policy here branches on which one it was**. The detection path
creates no pod and submits no bring-up, ever; a successful Retry clears the recorded error, so a
recovered env converges `running`, not `error`.

**Cost.** The confirming read is the one piece of synchronous network IO on the watch thread. Gate 2
bounds it: only an env that is marked, error-free, and shows no alive pod in the cache reads at all —
i.e. one that has *genuinely just lost its pod*, plus the rare lossy-cache blip — and the **recorded
error is a latch**, so the repeats stop. The read is bounded
(`IMPERATIVE_REQUEST_TIMEOUT_SECONDS`, see [imperative-client.md](../kubernetes/imperative-client.md)),
and an apiserver slow enough to matter has already broken the watch itself, which the crash-only
watchdog polices.

**Blast radius — and the port-less gap.** The change hook is **not** a pod-delete hook: it fires for
every pod **and service** event, and from the resync replay for **every cached env-id** on each stream
reconnect (the routine 300 s server timeout of *both* streams). That is a feature — a force-delete
(zero grace) produces no further pod events at all, so the env's own Service churn, or the next
replay, is what carries the detection. The exception: a **port-less env** has no Service, so once its
pod is gone it drops out of `LiveCache.env_ids()` entirely and the replay never revisits it. For such
an env a departure lost in a stream gap is caught **only by the recovery pass**.

## The corpse: the eviction that leaves the pod behind (D154)

A node-pressure eviction does **not** remove the pod. It leaves the object in phase `Failed` with
`status.reason=Evicted`, and — env pods being `restartPolicy: Always`, with nothing in the controller
or in Kubernetes to recreate one — that pod is dead for good. Such an env was already **loud** and
completely **mute**: [status derivation](../state/status-derivation.md) read the failed phase as
`error`, which emitted the one loud `environment.error`, while *nothing recorded why* — so the
operator's error card explained nothing beyond a bare `Last restart: Evicted` line.

The recorder is the `failed` row of the table above: the **same** hook, the **same** gates in the
**same** order, the **same** confirming read and the **same** serialised write half as the departure
branch — only the words differ. That is deliberate: a `failed` verdict is exactly as racy as an
`absent` one (an operator Retry landing mid-read replaces the corpse), so a second, unguarded write
path for it would have to re-derive every suppression the first one already has, and would get one of
them wrong.

**The message is curated, never dumped.** The recorded detail is what the operator reads (it becomes
the `status_reason` and the body of the error card), so it says what happened in words, never a raw
Kubernetes token pasted into a sentence. The token is not lost by that: the bot renders it on its own
`Last restart:` line whenever the pod object is still there, and (slice 082, task 07) the controller
logs it verbatim — the log is where dumping is exactly right, because it is read by an operator
*diagnosing*, not one reading a card.

**And the message claims only what the controller knows — which is less than the pod object carries.**
What the recorder is handed is **not** the pod's `status.reason`. It is whatever `live._restart_reason`
lifted into `LivePod.restart_reason`, and that extraction was written (slice 007) to answer *"why did
this pod **restart**"*, not *"why did this pod **die**"*. It reads exactly two fields on a container —
`state.waiting.reason` (only `CrashLoopBackOff`) and `last_state.terminated`, the termination of a
**previous** instance, i.e. a restart the pod *survived*. It **never reads `state.terminated`**, which
is where the terminal reason of the instance that just died lives.

So on a corpse, what actually arrives is: `Evicted` (the one pod-level token that is lifted); or a
token from an **earlier restart the pod survived** (`OOMKilled`, `Error`); or **nothing** — and
"nothing" is the *common* case, because it swallows both shapes one would most expect to speak:

- a **graceful node reboot** — pod-level `Shutdown`, and the dead container's `state.terminated:
  ContainerStatusUnknown`. Both fields are unread; the recorder gets `None`.
- an **admission reject** — pod-level `NodeAffinity`, `UnexpectedAdmissionError`. Same.

`restart_reason is None` therefore means *"this controller holds no cause"*, and it does **not** mean
*"the cluster reported none"* — nothing here ever read the fields that would say. The message must not
make the second claim, and does not: **no branch says "the cluster did not say"**. (It used to, on
every non-`Evicted` corpse — printed directly beneath the bot's own `Last restart:` line showing a
token, so the card contradicted itself one line apart. That is the claim task 06a retired.)

| what the recorder **holds** (`LivePod.restart_reason`) | what the detail says |
| --- | --- |
| `Evicted` | the eviction sentence: the node came under memory/disk pressure, the pod is dead, Start it. |
| **a token from an earlier restart the pod survived** (`OOMKilled`, `Error` in `last_state.terminated`) — the only non-`Evicted` token the extraction lifts | the pod is dead and must be Started; a reason **is** in hand (the bot is showing it on `Last restart:`, so denying it would contradict the card), and it is about that earlier restart, so it names **no cause for the death**. The message says exactly that — it does not dress a stale restart token up as the cluster's statement about this death. |
| **nothing** — the node reboot, the admission reject, anything whose token the extraction drops | the pod is dead and must be Started, and the controller has **no cause to name** for it. It says that, and nothing about what the cluster did or did not report. |

Neither of the last two rows offers *"perhaps an eviction"* as a guess: a node-pressure eviction
**always** carries pod-level `Evicted`, which is lifted unconditionally, so it always takes the first
row — and the other two have thereby *established* that this death was not one.

**The known gap, stated rather than papered over.** The pod object routinely carries the answer while
the controller cannot name it: the reboot's `Shutdown` / `ContainerStatusUnknown`, the admission
reject's `NodeAffinity`. Both the **pod-level** token and the corpse's **terminal container** reason
(`state.terminated`) are dropped by the extraction, so the message is honest but poorer than the
cluster's own knowledge — and, for the same reason, the bot renders **no** `Last restart:` line for
those pods at all. Closing it means teaching `live._restart_reason` to answer the *death* question as
well as the *restart* one, which moves what the bot's `Last restart:` line shows and touches slice
007's restart-reason contract — a **separate change**, not a text fix in this recorder. Parked in
Triage as [#211](https://trello.com/c/MvS9jEHx/211-controller-cannot-see-why-a-pod-died-the-restart-reason-extraction-answers-the-wrong-question).

**One incident, one message — and it falls out of the invariant, not out of a guard:**

- **repeat observations** of the same corpse are no-ops, because the recorded error is the **latch**
  (gate 2). The corpse therefore costs exactly **one** confirming read, like every other incident.
- **a later removal of that corpse** — a k8s reap, or the operator clearing it by hand — records no
  *second*, contradictory "your pod went away" error: the departure branch is declined by that same
  gate, and the eviction message stays the message.
- **the operator's Retry** — against a corpse that was already dead when `/start` ran, i.e. the common
  case — is silent for its **whole** length, including the slow half where `create_service`'s replace
  enters this hook with the corpse still lying there: `set_op(start)` cleared the marker, and a failed
  pod is **never evidence**, so nothing re-stamps it. Note what this does *not* rest on: the job slot,
  which a merely queued bring-up does not hold.

**The one case it does not cover** is the one the invariant already names: a bring-up that starts
against a **live** pod re-stamps the marker (correctly — the pod is alive), so if *that* pod is then
evicted mid-bring-up, the recorder fires during the operator's own Retry. The error is honest — a real
eviction happened — and the completing bring-up clears it, so the env converges `running`. It is
**not** suppressed by letting a failed pod stamp the marker: that would re-open the quiet-Retry
re-fire above, which is strictly worse. So "exactly once" holds for the common Retry, and is not
claimed as an absolute.

## The rule a controller-initiated pod delete must obey

The dangerous interval is **the window in which the env has no live pod while the marker is still
present** — precisely what the absent branch fires on. Today's five pod deletes are all safe, but they
are safe for **two different reasons**, and a future one must pick one of them deliberately:

> **A controller-initiated pod delete must ensure that, for the whole window in which the env has no
> live pod, *either*:**
> **(a) the marker is clear** — record a new op first (`set_op` is today's only clearer), as stop, kill,
> delete and the compensating delete all do; **or**
> **(b) the deleting code holds the env's job slot for the entire window** — i.e. it deletes *and*
> recreates the pod inside `gate.job`, as `create_pod` does when it replaces a dead same-named pod.
> **And it may only leave that window without a pod by recording an `error` before it releases the
> slot**: `create_pod` can give up between the delete and the create (the same-named pod never went
> away — [`PodNameStillTaken`](../kubernetes/imperative-client.md)), and what makes *that* exit safe
> is that `_bring_up`'s `except Exception` → `_record_error` runs **inside** the same
> `with self._gate.job(...)` block, so the error is latched while the slot is still held and the
> detector's own no-recorded-error gate (`_suspect`) takes over the instant the slot's does not.
>
> A raw `delete_pod` that does neither leaves the marker intact with no pod, and the departure looks
> uncommanded: the detector will latch a loud, durable `error` on a healthy env.

Note what is *not* the reason (b) is safe. "A failed pod cannot be carrying the marker" is a category
error — the marker lives on the **env record**, not on the pod, and the very pod being deleted may have
stamped it while it was alive. It is safe because the `[delete → recreate]` window lies **entirely
inside** `gate.job`, so the slot is provably held for its whole length; there, and only there, the
detector's job-slot gate is *the* suppressor rather than defence-in-depth.

That last sentence is a claim about the **detector**, so the detector has to earn it. Holding the slot
for the whole window is necessary but not sufficient: the detector *asks* about the slot at one instant
and *acts* on the answer after a network round trip, so a bring-up can take the slot, delete and
recreate the pod, and release it again entirely inside that gap — and a detector that only asked
`in_flight` would see `None` before and `None` after, conclude nothing had happened, and record "your
pod went away" about a pod KubeCoder had just recreated. That is why the gate is asked as a **job
epoch** and re-checked under the store lock (above): it converts "no bring-up is running" into "no
bring-up has run since I looked", which is the fact option (b) actually depends on.

**The [boot upgrade roll](upgrade-roll.md) (D156) takes (a)** — and it is the reason the rule is
written down. It deletes a **live** pod on every env it rolls, and it does so by driving the ordinary
`stop()` → `start()` ops, which record `op=stop` before touching the pod: the marker is therefore
already clear for the whole no-pod window. **A rolled pod is a commanded departure and is invisible to
the detector above** — including the roll's force-Kill escalation, which records its op first too. A
restart that deleted pods outside both conditions would flag every healthy env it rolled `error`.

## No pod, past grace: detect and record — never auto-re-drive (D2)

`RecoveryService.recover_stuck` scans **every env folder on the share** (not only cached envs — a
create interrupted before its Service ever existed is on disk but unseen by the watch). An env is
**stuck** iff its op is `create`/`start`, it has no recorded error, it has no live pod, and the grace
window — measured from `opSetAt` (see [storage-and-metadata.md](../state/storage-and-metadata.md)) —
has elapsed. The grace is set well past the ordinary bring-up, so the pass is a **backstop** and not a
race with the happy path.

It is a **heuristic, not a guarantee**, and the difference matters: a bring-up that a pool thread has
picked up holds the [job slot](gate.md) and is skipped for however long it runs (a >300 s clone
included), but one that is still **queued** behind the four bring-up workers holds no slot — and a
cold-repo clone ahead of it in the queue can leave it there past the grace window. Such an env *is*
judged stuck and flagged `error`. That is deliberate and self-limiting (see the sticky-error guard
below), and it is exactly why the text the pass records claims **no cause** — see the marker-absent
branch.

For such an env it **records an error** so status derives `error` and the env is retained for the
operator to **Retry** — it deliberately does **not** auto-re-drive the bring-up. The operator's Retry
re-runs the existing bring-up, which the idempotent-apply fixes make safe to repeat (see
[imperative-client.md](../kubernetes/imperative-client.md)). One env's failure never aborts the pass.

**Why the pass keeps a grace the live detector does not have.** They are different questions. The
detector is handed an *event* about a pod it can still confirm with a read, so it decides in seconds
and needs no waiting period. The pass only ever sees an *absence* — "this env has no pod right now" —
and an absence is exactly what a bring-up in progress looks like, so the 300 s grace (measured from
`opSetAt`) is what separates "not yet" from "never". It costs a departure nothing: an env that has
been up a while carries an *old* `opSetAt`, so it is past grace the instant its pod goes, and the
startup kick fires for it immediately. The pass is the **backstop**, not the fast path.

### The marker says which incident it is — and where it doesn't, the text says so

Two histories reach the pass with the *same* shape (no pod, no error, past grace), and only the
**pod-alive marker** distinguishes them:

| the marker is… | what is known | the error recorded |
| --- | --- | --- |
| **present** | the controller observed this env's pod **alive** under this very op, and it is gone now | the **departure** error — literally `departure.departure_error`, the *one* definition of that text (`departure.py`). Same incident, same words. |
| **absent** | nothing ever observed a pod for this op | an error that **claims no cause**: it says only what the pass establishes (no pod; the `create`/`start` it is under was set more than the grace window ago), names the histories it cannot rule out as *possibilities*, and points at Retry. |

The marker-present branch exists because a departure can be **invisible to the live detector**, and
for two structural reasons rather than bad luck: a pod that vanished **while the controller was
down** produces no `DELETED` at all (the restarted controller's relist simply never sees it), and a
**port-less env** has no Service, so once its pod is gone it drops out of `LiveCache.env_ids()` and
the resync replay never revisits it — for that env the pass is the **only** backstop.

The marker-absent branch is where the honesty is load-bearing. **Three** histories produce it and
**the pass cannot tell them apart**: a bring-up that died between the object-apply and the pod-create
(D2's original case — every deploy restarts the controller); a pod that departed *before this
controller ever observed it alive*, so nothing could stamp the marker (the one-off window below); or
a bring-up that **has not run yet** — submitted, but still queued past the grace window (the second
bullet below), where nothing was interrupted and no pod ever went away. So the text asserts **none**
of them. The old text asserted the first two as fact — *"the controller restarted mid-bring-up: … its
pod was never created"* — and handed that verdict to an env that had been running for weeks before it
was evicted. Today's names them as possibilities, and claims no more than that: it does not tell the
operator the truth is one of the ones it lists.

**And it stops at what the pass actually checks.** Two more claims are missing from that text on
purpose, because they are not the pass's to make:

- *the environment's objects are in place* — the pass reads `metadata.json` and the live **pod**
  cache, and nothing else; it never looks at the ConfigMap / Secret / Service / RBAC. The failure it
  is describing is a process death *during* the object-apply → pod-create span, which can land
  **between** two object applies and leave them partial.
- *no bring-up is running for it* — the in-flight query is **not** proof of that. The job slot is
  acquired on the **worker** thread (see [gate.md](gate.md)), so a bring-up that has been
  *submitted* but is still queued behind the four bring-up workers — a cold-repo clone runs for
  minutes — reports nothing in flight for an unbounded time, while `opSetAt` was stamped at
  *submit*. Such an env can sail past the 300 s grace with its bring-up still in the queue.

The pass still **records** the error for that env, and that is deliberate: the shape is
self-limiting — the grace window keeps it rare, and the queued bring-up's own success clears the
error the moment it lands (see the sticky-error guard below), so the env converges `running`. What
it must not do is tell the operator, *as fact*, that nothing is running for their environment while
their cold clone sits in the queue. That is the same class of lie as "the controller restarted" —
the symptom that opened this slice — and the sentence, not the branch, is where it is fixed.

The pass **stamps before it judges**: the marker backfill runs at the top of the per-env loop, so an
env whose pod the warmed cache shows alive is stamped on the way past — and such an env is not stuck
anyway (no live pod is a precondition of stuck). The judging branch therefore reads the marker exactly
as it stood before the pass, which is the question it needs answered.

The pass is also the **pod-alive backfill**: it already walks every env folder and reads the live cache,
and its startup kick runs *after* the watch has warmed that cache — so every env whose pod is running
right now, including one that has been running since long before the marker existed, is observed and
stamped on the way past.

A stuck **stop** (a pod ignoring graceful termination, leaving the env in `stopping`) is out of this
pass's scope — it acts only on bring-up ops (`create`/`start`). The operator clears such an env with
the force-**kill** action (a zero-grace pod deletion; see [operations.md](operations.md)) rather than
any automatic re-drive (slice 051, D111).

## Don't fight a slow bring-up; never leave a sticky error (D131)

Two guards keep recovery from fighting a bring-up that is merely slow — and **only the second one is
absolute**.

First, `_is_stuck` also consults the [lifecycle gate](gate.md)'s in-flight query (via
`EnvironmentService.job_in_flight`) and **skips an env whose bring-up is actually running** —
*additional* to the 300s grace, not a replacement. It is **defence-in-depth, not a guarantee**, and the
boundary is worth being exact about: the job slot is acquired on the **worker** thread, so the guard
covers a bring-up a pool thread has already picked up (a legitimately slow — >300s pre-pod — clone
holds the slot for its whole run and is never flagged `error`), and it covers **nothing** for one that
is still *queued* behind the four bring-up workers, which reports nothing in flight for an unbounded
time. Such an env **can** be flagged `error` past the grace window. That is why no suppression argument
here may rest on the slot (`INVARIANT.md` §"The job slot is defence-in-depth"), and why the text the
pass records claims nothing about a running bring-up (see the marker-absent branch above).

Second — and this is the guard that actually closes that shape — a successful `_bring_up` **clears any
recorded error** on completion, so an error a recovery pass recorded can never outlive a now-Ready pod:
the queued bring-up that was flagged runs, succeeds, drops the error, and the env converges `running`,
not `error`. The clear is gated on there being an error to clear, so the happy path adds no metadata
write.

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

## The one thing the invariant costs

An env whose pod is **already gone, already terminating, or already failed at the instant the controller
starts** never gets a marker — nothing ever observes it alive. That is a one-off, one-deploy window (it
can only affect an env whose pod departed *before* this shipped, i.e. one that is already broken), and
it is paid for deliberately: the marker-absent path stays **honest about not knowing** rather than
guessing. Letting a terminating or failed pod count as evidence would buy that back at the price of a
false error on every routine restart and every Retry — which is the whole reason the two exclusions
exist.

**For the failed pod that price has a name, and it is a documented gap.** A pod that reaches a failed
phase **without ever having been observed alive under the current op** carries no marker, so gate 2
declines and the corpse gets **no explanatory error**. Two histories reach it: a pod created and
evicted between two observations, and the one-off env whose corpse already existed when this controller
first started. Such an env still derives `error` from the phase and still emits **exactly one** loud
`environment.error` — **no worse than before the recorder existed** — but its card carries no
`status_reason` to explain it. The recovery pass's marker-absent branch is the backstop for the
*pod-less* version of that history; for the corpse, the gap stands. It is **not** to be closed by
letting a failed pod stamp the marker.
