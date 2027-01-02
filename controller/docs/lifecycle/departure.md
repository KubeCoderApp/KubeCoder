# The uncommanded departure (D154)

An env pod that goes away without KubeCoder asking — an API eviction, a `kubectl drain`, a plain
`kubectl delete pod` — or that dies in place and is left behind as a `Failed` **corpse**. Env pods
are imperative: nothing in Kubernetes recreates one, and the controller recreates one for two
classes of departure only — one it was not awake to see, and one Kubernetes itself explains as
planned. Everything else caught *here* is down for good and has to be *told about*: `departure.py`
catches it the moment the pod starts terminating and records an honest error.
The durable evidence every verdict rests on is the [pod-alive marker](../state/pod-alive-marker.md);
the pass that starts those two classes of env again — the departures this detector cannot see, and
the ones it deliberately says nothing about — is [stuck-env.md](stuck-env.md).

## Fast, honest, never re-driven

**Error and notify at once; never auto-re-drive.** The env reaches `error` within seconds and the
operator re-drives with the Retry/Start they already have. The notification is what a client already
does with an env it watches arrive at `error` — the bot sends an alert to its alerts chats, loud like
every alert (D107) — so it needs nothing on the wire and nothing in the bot of its own
([change-reconciler.md](../surfaces/change-reconciler.md)). Auto-re-drive is
refused on the evidence: a manual `kubectl delete pod` and an eviction Kubernetes does not explain are
indistinguishable at the watch, so re-driving would fight a deliberate delete and thrash against a
pressured node. **This module creates no pod and submits no bring-up, ever** — where an env *is*
re-driven, the whole of this module's part in it is the error it does not write, and the
[stuck-env pass](stuck-env.md) is what acts. The detector sits on the change hook **ahead of the reconciler**, which
makes the transition `running → error` one step: the reconcile that follows re-derives status with
the error already recorded, and a recorded error wins over the pod
([status-derivation.md](../state/status-derivation.md)) — so no flicker through `starting`.

## The one departure that is planned

Kubernetes says so itself. A pod the **Eviction API** takes — what a `kubectl drain` goes through, so
what a node roll does to every env on the node — carries the pod-level `DisruptionTarget` condition
with the reason `EvictionByEvictionAPI`. The confirming read below is a full API GET, so that
condition is in hand at the moment of decision, and the verdict is to **record nothing, at any
severity**, leaving the marker and the op exactly as they stand. That record — a bring-up op, no
error, the marker present — is precisely what the [stuck-env pass](stuck-env.md) starts an env from,
so the envs a roll evicts come back with no operator action and nothing sits on their record for the
operator to clear. A scheduled roll is an expected event whose happy flow is that the environments
are up again after it, which is why not even a warning is written.

The branch keys on the condition's **reason**, never on its presence. A node-pressure eviction
carries the same condition under `TerminationByKubelet` and keeps the verdict below; so do a plain
`kubectl delete pod`, which carries no such condition at all, and a `--force --grace-period=0`
delete, which leaves no pod to read one off.

**The verdict outlives the pod, in memory, for the op instance it was taken under.** The condition is
readable only while the pod object is, and the drain deletes it seconds later — the pod's own
`DELETED` re-enters this detector, the confirming read finds it `absent`, and nothing is left to read
the eviction off, so the classification alone would decline the error and then record it one event
later anyway. The detector therefore remembers the planned verdict against the env's **op instance**,
the same identity the write half re-validates against (below), and a later departure under that
instance records nothing either. That memory is process-local and nothing writes it down, which is
the right inheritance for a replacement controller: it boots to the marker, no error, and the pass.
Its lifetime *is* the op instance, and `set_op` refreshes that on every call, so a Stop, a Retry or
the pass's own Start ends it — which makes it a memory of one eviction rather than a standing
suppression of `absent`.

**Where the question cannot be asked at all**, the answer is the same one and the pass again gives
it: a drain that takes the controller down along with the env pods leaves nothing awake to read any
condition, and what survives the outage is the marker ([stuck-env.md](stuck-env.md)).

## The marker says which incident this is

Every verdict here is the difference between what the [marker](../state/pod-alive-marker.md) records
and what a confirming read finds now, so an env holding **no** marker gets no verdict at all: the
detector cannot tell a pod that went away from one that never existed, and says nothing rather than
guess. (Where that same absence reaches the stuck-env pass, its text asserts no cause for the same
reason.) The gates, cheapest and most decisive first:

0. **the boot window (D236)** — until the lifespan arms this detector it takes **no** verdict of either
   kind, ahead of the cache read and of any confirming read. The watch's per-kind stream opens as a
   `list → watch` carrying no `resourceVersion`, so a boot re-delivers every surviving pod and
   Service as a synthetic `ADDED` ([watch.md](../state/watch.md)) — a *"here is what exists"*
   signal, not a report that anything left. Deciding off it races the boot
   [stuck-env pass](stuck-env.md), whose stuck predicate *is* gate 2, and whichever lands first
   wins: a departure recorded on the burst latches an error, and the latch makes that pass decline
   the bring-back for good. `close_boot_window()` is called from one place, the lifespan, on the
   line after that pass **returns**
   ([startup-and-daemons.md](../architecture/startup-and-daemons.md)) — never before it or during
   it, because the bring-back is what disarms this detector honestly: the start it issues clears the
   marker gate 2 rests on. The window shuts on that **call**, not on cluster traffic, so a fleet
   that goes quiet the instant boot ends still leaves the detector armed, and the next genuine
   departure is recorded on the ordinary path. Two alternatives were weighed
   and refused — un-latching gate 2 so a departure-only error no longer disqualifies an env from the
   bring-back, and serialising both decisions under the per-env metadata lock. Suppression corrects a
   category error instead of arbitrating a race, and it is the narrower change; the general lock-free
   race between gate 2's read and that same predicate in the pass stays knowingly open **outside**
   the boot window, never having been witnessed there.
1. **the cache** — no alive pod in `LiveCache`. A healthy env stops here on every event at zero IO
   cost; this is the mirror of the marker observer's own first gate.
2. **the record** (one lock-free read: op, error and marker together) — a bring-up op, no
   `error`-severity issue (the error is a **latch**: once written, every later event is a no-op),
   and **the marker present**. It precedes the read, which keeps an interrupted or not-yet-started
   bring-up — pod-less, error-less, hit on every hook entry — off the apiserver.
3. **the job slot**, taken as `job_epoch` *then* `in_flight` and re-checked at the write
   ([gate.md](gate.md) owns that ordering rule). Defence-in-depth everywhere but one place — the
   `[delete → recreate]` window `create_pod` opens inside `gate.job`, where the slot is *the*
   suppressor. Rest no other suppression argument on it: a *queued* bring-up holds nothing.
4. **the confirming read** — one `get_pod`, authoritative and rare, bounded by the imperative
   client's per-call deadline ([imperative-client.md](../kubernetes/imperative-client.md)).

The cache is only ever the **trigger** — it is lossy by construction, and the marker's stamp
confirms against the apiserver for the same reason ([pod-alive-marker.md](../state/pod-alive-marker.md),
[watch.md](../state/watch.md)). The read, taken through the same seam so the two can never disagree
about what the cluster says, is the evidence, and it has four outcomes:

| the authoritative pod is… | outcome |
| --- | --- |
| **alive** | do not fire — healthy, or freshly recreated. This neutralises every lossy-cache shape. |
| **terminating** or **absent** | **record the departure** — the pod is gone, or going, and nothing brings it back. Unless it is **planned** (above), which records nothing and leaves the pass to bring it back. |
| **failed** | **record the eviction** — a corpse is *present*, so it did not depart, but it is dead for good (below). |
| the read failed | **do nothing** — never latch on an unknown. The next hook entry retries. |

The hook is not a pod-delete hook: it fires for every pod **and service** event, and from the resync
replay for every env the controller knows about on each reconnect
([watch.md](../state/watch.md)). That is a feature — a zero-grace force-delete
produces no further pod events at all, so the env's own Service churn or the next replay carries the
detection instead — and gate 2 plus the error latch bound its read cost.

The **boot** entries are the one class that carries no such evidence, which is what gate 0 is for. A
list-and-watch re-delivers every object that already exists, so the hook fires for an env whose pod
is gone off that env's surviving Service alone — a re-delivery of what the controller *found*, and
indistinguishable at this hook from a departure it watched happen.

## The corpse: the eviction that leaves the pod behind

A node-pressure eviction does **not** remove the pod. It leaves the object in phase `Failed` with
`status.reason=Evicted`, and — env pods being `restartPolicy: Always`, with nothing to recreate one —
that pod is dead for good. Such an env is already **loud** and completely **mute**: status derivation
reads the failed phase as `error` and the projection carries it while nothing records *why*. The
corpse recorder is that explanation, and it is the `failed` row above — the **same** hook, gates,
read and serialised write half as the departure branch, differing only in the words. A `failed`
verdict is exactly as racy as an `absent` one (a Retry landing mid-read replaces the corpse), so a
second, unguarded write path would have to re-derive every suppression this one already has, and
would get one of them wrong.

Being the same procedure, the corpse arm rides **gate 0** with the departure arm: a corpse already in
place at boot is not explained off the burst. Such an env still reads `error` from its own failed
phase, and gains the recorded explanation on the first event that touches it once the window is shut
— at the latest on the first clean stream end, which replays `on_change` over every env within one
`WATCH_TIMEOUT_SECONDS` window ([watch.md](../state/watch.md)). Explaining it a window earlier would
cost a second, ungated path into the write half, which is the trade this module refuses everywhere
else too.

**The message is curated, never dumped** — the detail becomes the env's `status_reason`, the reason the
bot's failed alert gives ([issues-channel.md](../state/issues-channel.md)), so it says what happened
in words and the raw Kubernetes token goes only to the log. Two pod fields feed it: `restart_reason`
is consulted for exactly one value, the pod-level `Evicted`, while `death_reason` carries the
terminal cause of the instance that just died — keeping `Evicted` off the death field is what stops a
death from reading as an involuntary restart to a client that watches those pod facts
([../../../bot/docs/runtime/fleet-view.md](../../../bot/docs/runtime/fleet-view.md)).

| what the corpse carries | what the detail says |
| --- | --- |
| pod-level `Evicted` | the eviction sentence: the node came under memory or disk pressure, the pod is dead, Start it. |
| a **death token** (an admission reject, a container that terminated) | Kubernetes reported a terminal reason for the death, in the operator's terms — never the raw token. |
| **neither** | the controller has **no cause to name**, and says nothing about what the cluster did or did not report — it read only what `death_reason` could lift. |

Neither of the last two rows guesses *"perhaps an eviction"*: an eviction always carries pod-level
`Evicted`, so it always takes the first row and the other two have thereby established that this
death was not one. The log goes further — a `restart_reason` with no death token is a restart the pod
**survived**, logged verbatim *as what it is* and never captioned as the cause.

## The rule a controller-initiated pod delete must obey

The dangerous interval is **the window in which the env has no live pod while the marker is still
present** — precisely what the absent branch fires on. Every pod delete in the tree is safe today,
but for two different reasons, and a new one must pick one of them deliberately:

> **A controller-initiated pod delete must ensure that, for the whole window in which the env has no
> live pod, *either*:**
> **(a) the marker is clear** — record a new op first (`set_op` is its one clearer), as stop, kill,
> delete and the compensating delete after a supersede all do; **or**
> **(b) the deleting code holds the env's job slot for the entire window** — deleting *and*
> recreating the pod inside `gate.job`, as `create_pod` does when it replaces a dead same-named pod,
> **and it may leave that window without a pod only by recording an `error` before it releases the
> slot** (`_bring_up` records its error *inside* the same `gate.job` block, so the error latch takes
> over the instant the slot stops suppressing).
>
> A raw `delete_pod` that does neither leaves the marker intact with no pod: the departure looks
> uncommanded, and the detector latches a loud, durable `error` on a healthy env.

What is *not* the reason (b) is safe: "a failed pod cannot be carrying the marker" is a category
error — the marker lives on the **env record**, not on the pod. (b) is a claim about the *detector*,
earned by asking the gate as an **epoch**, since a bring-up can take the slot, replace the pod and
release it entirely inside the detector's own round trip.

The [boot upgrade roll](upgrade-roll.md) takes **(a)**, and is why the rule is written down: it
deletes a live pod on every env it rolls, through the ordinary `stop` → `start` ops that record
`op=stop` before touching the pod. A rolled pod is a **commanded** departure, invisible here.

## The verdict is written back under the lock, against the op instance it was decided from

The gates run **outside** the store lock — they must, because gate 4 is a network round trip and the
lock is never held across one ([gate.md](gate.md)). The record is therefore mutable for the whole
decision, and more than one watch thread enters the hook for one env while the API thread mutates
it. Acting on the gate-2 snapshot alone would be a check-then-act, and it would fire on a routine
`/stop`: the Stop lands mid-read, `set_op(stop)` clears the marker and deletes the pod, and the
stale verdict latches a loud *"your pod was evicted"* on a healthy, successfully stopped env.

So the decision captures the **op instance** before it gathers evidence and re-validates against it
*inside* `MetadataStore.locked` immediately before recording — the same discipline the marker's own
stamp follows ([pod-alive-marker.md](../state/pod-alive-marker.md)) — and a declined verdict logs
which world moved. Three racing shapes are closed by that check plus the epoch, none without it: a
commanded removal (its op is recorded first, so a read that finds the pod gone necessarily ran after
the `set_op` that vetoes it); a Retry landing mid-read, which clears the marker, recreates the pod
and has it re-stamped, so every *value* gate reads satisfied again while the verdict is about the
**old** pod; and a bring-up that runs *entirely* under the read, where the instance does not move and
only the epoch declines. **One incident, one message** then falls out of the error latch rather than
a guard: a later reap of a recorded corpse writes no second, contradictory "your pod went away", and
a Retry against an already-dead corpse is silent for its whole length because `set_op(start)` cleared
the marker and a failed pod is never evidence.

**The case it does not cover, and the gap it cannot.** A bring-up that starts against a **live** pod
re-stamps the marker legitimately, so if *that* pod is evicted mid-bring-up the recorder fires during
the operator's own Retry; the error is honest, and the epoch guard confines the write to the window
before the Retry takes the job slot, so the Retry's own issue-list clear erases it. Separately, a pod
that reaches a failed phase without ever having been observed alive under the current op holds **no
marker**, so gate 2 declines and no explanatory error is recorded — that env still derives `error`
from the phase and still reaches the operator as one loud alert, but that alert carries no
explanation. That is the marker's price, and it is **not** bought back by letting a terminating or
failed pod stamp the marker, which would trade it for a false error on every restart and Retry.
