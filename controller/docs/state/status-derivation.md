# Status derivation

An env's `status` is a **pure function** of the durable record (`metadata.json`) and the live pod
(D012/D046) — `derive_status(op, pod, watermark, errored)` in `status.py`, where the two record-borne
arguments are the desired op and the [last-Ready restart watermark](ready-watermark.md). Because it
is pure, a controller restart or a missed/duplicate watch event re-derives the same value; there is
no stored status to drift, and the watermark is a durable *input* rather than a stored verdict. What
the env *says about itself* is a separate channel with its own rules
([issues-channel.md](issues-channel.md)); the sources gathered around this function are
[reconcile-from-cluster.md](reconcile-from-cluster.md).

## The truth table

| op | pod | → status |
| --- | --- | --- |
| delete | any | deleting |
| stop | present | stopping |
| stop | gone | stopped |
| create/start | recorded error | error |
| create/start | gone | provisioning / starting |
| create/start | present, Failed phase | error |
| create/start | present, Ready | running |
| create/start | present, wedged Pending | error |
| create/start | present, crash-looping | error |
| create/start | present, not-ready | provisioning / starting |

The failed-phase set the table reads (`FAILED_PHASES`) lives in `live.py`, next to the pod extraction
and the one `pod_liveness` predicate every other consumer resolves through
([pod-alive-marker.md](pod-alive-marker.md)) — one source of truth, so the table and that predicate
cannot drift. The **provisioning vs starting** split mirrors the two creation paths in the lifecycle
state machine: a first build (`op=create`) reads `provisioning`, a resume (`op=start`) reads
`starting`. A recorded bring-up failure wins over the absent pod, because such a failure never created
a pod to read a phase from. Sticky-running across an involuntary pod restart is deliberately not
modelled — it would need stored history — so a briefly not-ready pod reads as provisioning/starting.
The one not-ready pod that does not is the one whose restarts have piled up past the crash-loop
threshold with no Ready in between, below.

## A wedged-Pending pod derives `error`

A `Pending` pod blocked on a reason that cannot self-resolve without an operator fix and a pod
recreate genuinely *can't start*, which is the demarcation for `error`. The classifier is
`wedged_reason` (`live.py`, beside `FAILED_PHASES` for the same no-drift reason): a `Pending` pod
whose container `waiting_reason` is in the fixed `TERMINAL_WAITING_REASONS` set
(`CreateContainerConfigError`, `CreateContainerError`, `InvalidImageName`), or that carries the
pod-level `Unschedulable` condition, is wedged; every other pod is not.
[manifest-guards.md](../lifecycle/manifest-guards.md) links here for the secrets-omission case, which
reaches the cluster as `CreateContainerConfigError`.

- **Reason-based, never time-based.** The predicate is a pure, instantaneous function of the extracted
  pod snapshot — no clock, no grace period, no stored verdict — so derivation stays re-derivable
  (D046) and the verdict self-clears the moment the pod is unblocked or replaced.
- **`ImagePullBackOff` is excluded**, by operator ruling: a stuck pull can self-heal and is already
  visible as `starting` plus the `Image pull failed: …` rider below. The still-coming-up reasons
  (`ContainerCreating`, `PodInitializing`, `Pulling`) are out too, so a healthy bring-up never flips.
- **One detection drives both surfaces.** The same predicate answer that turns the status `error` is
  what the projection branches on to file the explaining entry
  ([issues-channel.md](issues-channel.md)), so status and explanation cannot disagree. The rider stays
  null for a wedge — it is gated on the pending statuses — making this case issue-only.
- **The stuck-env pass never fires on it.** It requires the env to have *no* pod, so the two
  mechanisms are complementary. `pod_liveness` still reads a Pending pod as `alive` — it answers "is
  the pod present and not failed", not "can it become ready" — so the pod-alive marker and the
  departure detector are untouched.

## A crash-looping pod derives `error`

A pod that is `Running`, not ready, and keeps restarting a container is not coming up either, so it
takes `error` rather than the reassuring pending status and its `Starting pod` rider. The predicate
is `crash_loop_kind` (`live.py`, beside `wedged_reason` for the same no-drift reason). It answers
*is it looping* and *which loop* in one call — `CrashLoop.never_ready`, `CrashLoop.was_ready`, or
`None` — so the status and its explanation can never pick different halves.
`TERMINAL_WAITING_REASONS` is not the seam and is untouched — `wedged_reason` returns early on any
non-`Pending` phase, and this pod reports `Running`.

The two members are the same pathology over two populations, told apart by where the count comes
from. **`never_ready`** reads the pod's own Kubernetes counter (`LivePod.crash_loop_restarts`);
**`was_ready`** subtracts the [last-Ready restart watermark](ready-watermark.md) from where the
counters stand now. `never_ready` is asked first. Both compare against the **one**
`CRASH_LOOP_RESTART_THRESHOLD` (3): what the number is about is restarts taken with no Ready in
between, and whether the pod ever served changes only where that count comes from, not what counts as
a loop.

- **The signal has to be counted.** In its first back-off window a pod on its way up presents exactly
  what a permanently looping one does: `Running`, not ready, `CrashLoopBackOff` on both
  `restart_reason` and `waiting_reason`. Only a count separates them, and three is where a bring-up
  that stumbles once or twice still comes up quietly while a container that has been failing for the
  better part of a minute — kubelet's back-off doubles from 10s — is named. An env that takes two
  restarts and then comes ready is never called an error, on either half.
- **`waiting_reason` is deliberately not a term.** A looping container sits in `CrashLoopBackOff` only
  *between* attempts, so conjoining it would flap the env `error`↔`starting` once per back-off cycle,
  each flap riding a frame to every subscribed client ([change-reconciler.md](../surfaces/change-reconciler.md)). Both
  counts read the same through every window of a cycle.
- **`crash_loop_restarts` is its own extracted field, not a redefinition of `restart_count`.** It is
  the highest count any **one** container reports — a max, so N containers restarting once each never
  read as one container looping N times — and it scans `init_container_statuses` too, so a native
  service sidecar's loop is visible where `restart_count` (main containers only, and `pod.restartCount`
  on the wire) sees nothing. A container
  currently terminated *cleanly* is skipped, which keeps a finished regular init container's frozen
  count out of the number.
- **Only a pod that has never been Ready carries a non-zero one.** Kubernetes counts restarts over the pod's
  whole life and never resets them, so the raw counter means "restarts with no Ready in between" on
  such a pod and nothing like it on any other. Which pod this is comes off its own conditions: `Ready`
  cannot turn True before `Initialized` does, so a `Ready` transition no younger than `Initialized`'s
  is one the pod has carried, False, since it came up. Every other pod counts 0 — which is why the
  served pod needs a baseline of its own rather than a filter over this one.
- **The was-Ready count is a per-container delta against the watermark.** `LivePod.container_restarts`
  pairs each container the pod reports a status for — native sidecars included — with its own restart
  count; the watermark holds the same pairing as of the last Ready; the answer is the `max` of the
  per-container differences, a max for the reason `crash_loop_restarts` is one. A container the
  watermark does not name counts from 0 — where a counter starts. That is a defined default rather
  than a case to reason about: the watermark is read only against the pod it names, and a Ready pod
  carries a status for every container it runs, so a matched watermark names them all.
- **A watermark that does not name this pod reads as absent.** `ReadyWatermark.pod_uid` against
  `LivePod.uid` is the one comparison, and it is what keeps one pod's counters from being subtracted
  from another's — a replacement pod restarts Kubernetes' counters at zero, and nothing clears the
  field on an op change, so a record left over from a replaced pod is the ordinary case rather than
  the exception ([ready-watermark.md](ready-watermark.md)).
- **Absence is not evidence.** An env with no watermark for its live pod has no baseline, no delta,
  and reads exactly as it did before the watermark existed. That is the whole of the fallback: there
  is no second signal, because Kubernetes keeps only a container's last run.
- **A pod that serves between crashes is still not looping.** It goes Ready, which re-stamps the
  watermark and takes the delta back to zero, and its restarts reach the operator as the pod facts on
  the projection rather than as a diagnosis.
- **One detection drives both surfaces**, as for the wedge: the projection branches on this same
  answer to file the explaining entry, and *which member* fired picks the curated prose
  ([issues-channel.md](issues-channel.md)). The verdict itself is pure and instantaneous over the
  snapshot plus the watermark (D046) — nothing is stored, and it is gone on the first read after the
  pod goes Ready or is replaced.

## `LivePod.deleting` is consumed, but not here (D154)

A **terminating** pod (a deletion timestamp is set) is *still a present pod* to this table: `op=stop`
→ `stopping`, and under a bring-up op it derives the pending value from its `ready` flag. The flag's
consumer is the [uncommanded-departure detector](../lifecycle/departure.md), which reads it through
`pod_liveness` as the **earliest signal** that an env's pod is leaving, while the pod is still there
to prove it existed. The detector records an error, and *that* recorded error is what this table turns
into `error`, on the row already here — so a departing env goes `running → error` in one step rather
than flickering through `starting`, and this function learns no new rule.

## The `status_reason` rider (D092)

When the env detail is projected (`store.py`), a curated `status_reason` is attached for the operator:

- the **newest recorded `error`**'s detail always wins (`EnvMetadata.latest_error`) — and a
  **title-only** entry therefore rides no reason at all, which is a valid entry rather than a hole
  to backfill from the title ([issues-channel.md](issues-channel.md)). A stored **warning** does not
  take this branch either: it is not a failure, so it neither becomes the env's `status_reason` nor
  robs a healthily-provisioning env of the phrase below;
- otherwise, **only** for a still-coming-up env (the derived pending statuses — not `pod.ready`, so an
  env derived `error` gets no misleading rider), the live pod's raw `waiting` reason and image — as
  its catalog entry wrote it, never the digest a facility image was composed at
  ([pod-composition.md](../kubernetes/pod-composition.md#facility-images-are-composed-by-digest-and-no-pull-policy-is-forced-d274)) — are curated into `Downloading <image>`, `Image pull failed: <image>`, or else `Starting pod`. The raw
  Kubernetes token is never surfaced, and a pull reason with no image falls back to the generic
  phrase rather than emit `Downloading None`.

The curated phrase advances **live** during a long image pull, because `status_reason` is part of the
projection the change gate compares, so a change to it alone rides a frame — the watch drives it as
the pod's waiting condition changes (see [change-reconciler.md](../surfaces/change-reconciler.md)).

### A Failed-phase pod is explained through the recorded-error branch (D154)

A `Failed` pod — the node-pressure eviction that leaves the pod object behind — derives `error` off
the phase and gets no *pending* rider, the second bullet being gated on the pending statuses. Its
explanation arrives through the **first** bullet instead: the [failed-pod
recorder](../lifecycle/departure.md) records an honest error for it, so the rider is that error's
detail with no new rule here. Derivation stays a pure function of
`(op, pod, watermark, errored)`; something else writes `errored`. That recorder declines a pod which reached a failed phase **without ever having been
observed alive under the current op** ([pod-alive-marker.md](pod-alive-marker.md)), so such an env
carries no `status_reason` — the rider has nothing stored to read. It is still explained: the
projection files its own failed-phase entry onto the [issues channel](issues-channel.md), so the card
says what happened even when the rider is silent.

## Worker-derived detail is presence-based, not suppressed (D092/D099)

The worker's live detail — advisory-setup progress (`setup`), whether that sequence is still running
(`setupRunning`), tunnel state, sshd state and the web editor's — comes from the in-memory
`WorkerStatusCache`, which
holds the last `WorkerStatus` pulled from a running env's `GET /status` (see
[notifications.md](../surfaces/notifications.md)). The projection attaches that detail purely from
**cache-entry presence**: a running, reachable env has an entry and projects its detail; a stopped or
unreachable env has no entry and projects none. The web editor's block (`store.py`'s
`_editor_capability`) is that rule with one more input: its `address` joins the pod's IP to the gate
port the worker reports, so an env with no entry **or** no pod IP reads `none` with no address, never
half of one, while its `basePath`, fixed by the env id, rides every read.

`setupRunning` rides that same presence gate rather than carrying a third state: an entry that has
not claimed finality is a sequence still running, and an env with no entry is running none, so the
field answers `false` rather than a stale `true`. It reads the worker's own `setupFinal` claim and
**never** `setup.overall`, which reads `succeeded` in every gap between one step's outcome and the
next step being appended — that gap is why the worker carries finality as a field of its own
([the worker's half](../../../worker/docs/setup/advisory.md)). It is what tells a consumer of env
state that the sequence is over, and it is the only thing that does.

**There is no suppression step, and there must not be one.** A restarting or stopped env structurally
cannot show a stale "Setup succeeded" line because the data is not there — `WorkerStatusCache.pop`
evicts the entry on every exit from running-and-reachable. Absence is a property of the source, not a
status-keyed filter over it; adding such a filter would put two places in charge of what the operator
sees, which is how one of them ends up wrong. A setup-status change also rides a frame —
[change-reconciler.md](../surfaces/change-reconciler.md), [notifications.md](../surfaces/notifications.md).

## A stopped env's session set comes off the worker's registry (D234)

The env's **session set** comes off the same `/status` document and is deliberately outside the
presence rule above: it is not projected onto `Environment` at all (D233), and it does not degrade to
absence with the cache entry — because where the cache cannot answer, the worker's own disk can.
`EnvironmentStore.sessions` returns the cache entry's set while there is an entry, and otherwise
reads the session registry
`runtime-state.json` off the env's `state/` dir (D099 as narrowed,
[storage-and-metadata.md](storage-and-metadata.md)). So a **stopped** env reports the sessions its
worker last persisted, which is exactly the set that env's next boot restores; the read is forgiving,
and a file that is not there or not readable reports no sessions rather than failing the projection.

The two sources differ in kind, and that is the point. The live set carries both tmux-backed and
headless sessions; the registry carries the tmux-backed ones only, because a headless session is an
in-memory reservation the worker never persists — so a stopped env promises no session that would not
come back. Every registry row reads `working: false`: the registry holds no live verdict. The rule runs the same way for a **running** env whose worker has gone unreachable: its
cache entry is evicted too, so it shows no headless rows until that worker answers again.

