# One run: the prompt runner

What `PromptRunner.run` (`prompt_run.py`) does with one run, from picking an environment to ending
it. A timer's run goes through it ([schedule.md](schedule.md)) and so does a prompt run
([prompt-runs.md](prompt-runs.md)). With one mechanism, a prompt run is a timer's run step for step.
The outcome each step yields, and what the record carries, are the contract's ([How a timer
runs](../../../docs/api/controller-api.md#how-a-timer-runs) and its reason table). This doc is the
mechanism, and why it has this shape.

## The runner knows no timer

The owner of a run hands `run` a `RunRequest` (repo, prompt, model, reasoning effort, and the timer
whose scheduled firing it is, if any), a label and
a `report` callback. The label names the run in log lines and in another run's judged detail:
`timer <id>` or `prompt run <id>`. `run` answers how the run ended, a `RunEnd` (`RunSuccess` or
`RunFailure`). What that end becomes is the owner's: a timer's `lastSuccess` or `lastFailure`, or a
prompt run's webhook body. The timer's `running` marker, its overlap guard and its records wrap the
run; the runner holds none of them.

`report` is awaited with a `RunReached(env_id, started_environment, session_name)` at the pick or
the accepted start, and again once the session exists; a scheduled run that waits for a slot
reports `RunQueued(until)` first (D284). The owner keeps it on the share, in the
timer's `running` or the prompt run's in-flight file. A restart loses the runner's memory, and the
boot pass needs to know how far a lost run got. A `report` that raises is a run that raises (below).

There is one runner, `ControllerContext.prompt_runner`, built in both composition roots. It holds
every run's claims and the pick lock, so a second runner would let a timer run and a prompt run
take one environment.

**No run picks before the boot pass.** `run` first waits on `_recovered`. `PromptRunner.recover
(*passes)` runs every owner's pass over the runs a previous controller left in flight, then sets
`_recovered` in a `finally` ([schedule.md](schedule.md#the-boot-pass)). A pass claims each
environment a lost run started, and a pick made before that could take it.

## D268 — a run takes an environment or is skipped

A run takes its project's first **available** environment, else starts a stopped one, else is
skipped. The run itself is never retried: the operator prefers a skip to a retry. A timer's skip
consumes its occurrence and says why in `lastFailure`, and a cron timer's next occurrence is its
next chance. A one-off has no next occurrence, so its timer runs it again an hour later, up to three
times ([D304](schedule.md#d304--a-one-offs-failed-run-is-retried-then-held-in-the-error-state)).
Only a scheduled run may wait, and only for a slot, bounded by `timers.queueMinutes` (D284, below);
a run now and a prompt run never wait. An environment the run started is stopped again afterwards,
under a guard. The run works in the environment's own checkout, the working tree its sessions share,
which is why "available" means nothing is using it, as the environment's own worker judges use
([D269](../../../worker/docs/sessions/working.md)).

## A scheduled run may start above the cap, on a lease (D283)

`RunRequest.scheduled_timer` names the timer whose scheduled firing the run is, and is `None` for a
run now and a prompt run: `TimerScheduler._run(timer, scheduled=…)` sets it on the tick's path only.
`_start` passes it to `EnvironmentService.start(env_id, overflow_timer=…)`, and the gate admits such
a start up to the node's `maxEnvironments` plus `timers.overflowSlots`
([admission.md](../lifecycle/admission.md#the-timer-overflow-allowance-d283)). A start the count
already puts at or above the node's own cap is an **overflow start**, and its pod carries the lease:
the annotation `kubecoder.local/overflow-lease`, whose value is the timer's id
([pod-composition.md](../kubernetes/pod-composition.md#the-pods-controller-internal-annotations)).
The slots are overflow, not a budget of their own: below the cap a scheduled run's start takes an
ordinary slot and its pod carries no lease. A capacity-exempt environment's start takes no slot at
all: the gate admits it on any count and never as an overflow start, so its pod carries no lease
either ([admission.md](../lifecycle/admission.md#a-capacity-exempt-env-holds-no-slot-d290)).

**The lease keeps the slots free for timers.** An environment whose pod carries it is always stopped
when a run on it ends — the forced stop, below — whoever has moved into it meanwhile. Nothing warns
or protects a user who does; the stop and the message after it are the whole reaction. The lease
belongs to the pod, never carried to a new one: every recompose builds the pod from scratch and only
an overflow start's composition writes the annotation. So no automatic path ever restarts a leased
environment. A controller restart ends every run in flight, so at boot every lease has lost its run
and the controller stops each leased environment before the upgrade roll walks; the roll stops one
it still reaches instead of restarting it
([upgrade-roll.md](../lifecycle/upgrade-roll.md#a-leased-env-is-stopped-not-rolled)). The stuck-env
re-drive acts only on an environment with no pod object, so it never meets a lease. An explicit
restart (`kc env restart`, the fleet `restart_environment`) ignores the lease: the new pod goes
through the ordinary gate, without the allowance and without a lease, and a full node refuses it
([restart.md](../lifecycle/restart.md)).

## A scheduled run waits for a slot, first in, first out (D284)

With `timers.queueMinutes` above 0, a scheduled run whose start is refused admission waits for a
slot instead of ending `skipped / no-capacity` (`_waits`). It holds no claim and not the pick lock
while it waits: every `QUEUE_POLL` (30 s) until the wait runs out, `_execute` picks or starts
afresh, so an environment of its project that has come available meanwhile serves it at once,
without a slot. A run reports `RunQueued(until)` when it starts waiting, and the owner keeps it as
the timer's `running.queuedUntil` (the wall clock plus `queueMinutes`); the report of the
environment reached clears it. The wait's own deadline is event-loop time. A run whose wait runs out
is `skipped / no-capacity`, carrying its last attempt's judged environments. A waiting run that
finds no stopped candidate to start keeps waiting, since an environment may still go idle.

**First in, first out orders the claim on a freed slot, and nothing else.** `_waiting` lists the
waiting runs, longest-waiting first, and each run's `wants_slot` records whether its last attempt
found a stopped candidate that would hold a slot — one that is not capacity-exempt. A run that waits
does not start such a candidate while a run ahead of it in `_waiting` wants a slot (`_behind`); a
newly fired scheduled run in that case joins the back of the queue instead of taking the free slot.
A waiting run whose own project's environment comes available takes it at once, behind nobody, and
so does a run whose stopped candidate is capacity-exempt: it wants no slot, so it starts that
candidate without giving way, and no waiting run gives way to it. A newly fired run with nothing to
pick and nothing to start is still `skipped / in-use` at once.

The wait does not count toward `timers.runTimeoutMinutes`, which starts at the send. The run counts
as running while it waits, so an occurrence due meanwhile is consumed as an overlap; a controller
restart during the wait ends it `failed / controller-restarted`, like any run in flight.

**A deleted timer's run ends before it picks.** Each attempt of a scheduled run, the first included,
starts under `_pick_lock` by asking `timer_exists` — `TimerService.exists`, an in-memory read —
whether its timer is still there (`_timer_deleted`). A run whose timer is gone ends
`skipped / no-capacity` at that attempt, logged at Info: it starts nothing and sends nothing. The
end is the owner's to record, and the owner of a deleted timer discards it. Until that attempt,
`_behind` passes over the run, so no run behind it in `_waiting` gives way to it. A run past its
pick goes on to its end; a run now names no scheduled timer, so it is never asked.

## The pick

Picks run under `_pick_lock`, so runs pick in the order they were started. `_candidates` lists the
project's environments that no client manages: the fleet list filtered by `project_slug` and by
`managedBy` being null, ordered by `visible_name_key` over the display name, else the env id. That key is the contracts package's shared rule, and the bot
orders its env list by it too
([shared-rules.md](../../../packages/kubecoder-contracts/docs/shared-rules.md)). `_pick` takes the
first candidate that both checks below clear. Every candidate passed over lands in the end's
`judged` list with the check's detail.

**D297 — a managed environment is never a candidate.** An environment a client manages
([operations.md](../lifecycle/operations.md#the-managing-client-d296)) is that client's own, created,
reset and deleted by it, so no run puts a prompt into it or starts it — it is not even judged. A
project whose only environments are managed has no candidate at all, and its run is
`skipped / no-environment`, exactly as a project with none.

- **`_unavailable` reads the controller's own state.** It rejects an environment that another run's
  claim holds, that is not `running`, that is not in `normal` mode, that has a lifecycle job in
  flight (`EnvironmentService.job_in_flight`), or whose setup is still running
  (`Environment.setup_running`). `running` is derived only for an env with no recorded error
  ([status-derivation.md](../state/status-derivation.md)), so there is no separate error check.
- **`_working` is the live read.** `SessionService.list` calls the worker's `GET /sessions`, the
  pull behind `GET /environments/{envId}/sessions`. Any session whose `working` is set keeps the
  environment from the run. A refused call (`worker-unreachable`, say) makes the environment
  unavailable, and the refusal's title is its judged detail.

**The live read, not the cached session set.** The worker-status cache, and so the fleet stream's
`sessions` frame, moves only when the worker pokes the controller. A status move that pokes nothing
leaves the cached `working` behind the worker's own verdict
([working.md](../../../worker/docs/sessions/working.md#the-verdict-north-of-the-worker)). Putting a
prompt into someone's checkout is decided on the verdict as the worker computes it now. The same
read serves the re-check after a start and the guarded stop; the forced stop reads the same listing
for the names of the sessions it ends.

## Claims

The pick records a claim in `_claims` before `_pick_lock` is released. The map goes from env id to
the run's `_Claim`, which carries its label and is compared by identity. Every other pick honours a
claim, whatever the worker reports: a freshly created headless session reads idle until its prompt
is sent, so a live read alone would let two runs take one environment. Another run's claim is the
judged detail `taken by the run of <label>`.

A claim belongs to one run, not to its timer. So a timer's next run can start while the boot pass's
guarded stop of its lost run still holds that run's environment. `lost_run_stop` takes that claim
when it is called, before the stop it returns is awaited. A run's claims are released when `run`
returns, whatever the ending. `_claims` is touched on the event loop only.

## Starting a stopped one

When `_pick` finds nothing, `_pick_stopped` claims the first candidate it may start, still under the
lock, and hands back the candidate itself, so the caller can read whether it is capacity-exempt.
That candidate must be `stopped`, in `normal` mode and unclaimed, with no recorded error. The
error is read off the record (`MetadataStore.read(...).has_error`), because a stopped env derives no
`running` to imply there is none.

An environment another run is starting is that run's claim. Without the claim it would be started
twice, because `start` submits a new bring-up for any environment not yet `running`. With no
candidate to start, the run is `skipped / in-use`, carrying every judged environment.

`_start` releases the lock before it calls `EnvironmentService.start` off the loop. That call's own
`check_admission` runs before any side effect, so its `admission-blocked` refusal is the capacity
probe: `skipped / no-capacity`, or the wait of a scheduled run that waits (D284). Any other refusal
is `failed / start`.

An accepted start is reported at once, `started_environment` true, so the owner has it on the share
and the boot pass can find an environment a lost run started. The run then holds on
`EnvWaitService.hold(settled, DEFAULT_WAIT_MS, anchored=True)`: the wait a `?wait=settled` start
gets, anchored to the bring-up this start scheduled. An environment that does not settle within that
budget, or settles `error` or `stopped`, is `failed / start`, naming that environment alone. A
settled one is judged again, `_unavailable` and the live read both. If something took it meanwhile,
the run is `skipped / in-use` and names it, its judged entry replaced in place with
`after its start: <detail>`.

## The turn

`_drive` runs the standard headless plumbing in process, on the same `SessionService` calls the
headless routes proxy:

1. `create_headless`, with the request's `model` and `reasoningEffort` and nothing else;
2. `send` of the prompt;
3. a walk of `response`, the worker's SSE passed through, to the terminal `result` event
   (`_read_result`).

A stream that ends short of the result, or drops at the transport, is reopened after `REOPEN_DELAY`
(1 s) at the `offset` of the last `log` or `message` frame read, so frames already seen are not read
again.
`timers.runTimeoutMinutes` bounds the send and the walk (`asyncio.timeout`); the pick and a start do
not count against it. On expiry the run interrupts the turn.

A result carrying `isError` or `interrupted` is `failed / turn-error`: an interrupt the run did not
make is someone else's. A refused session call of type `worker-unreachable` or `conflict` is `failed
/ worker-unreachable`, since `conflict` there means the environment stopped under the run. Any other
refusal is `failed / turn-error`. The result text is clamped to `RESULT_LIMIT_BYTES` (4096) of
UTF-8, keeping its tail behind a `…` that the limit counts. A timer's store, every read and every
frame carry the text, and a prompt run's webhook body carries the same record.

## Ending the session

The session is ended in every outcome that created one (`_close`), so no run leaves a session behind
for the worker's idle reaper. First, after the turn and any timeout interrupt, `_close` reads two
things the session's end destroys. The worker deletes a headless session's condensed log when the
session ends ([headless-engine.md](../../../worker/docs/sessions/headless-engine.md)), and the name
is free to be reused.

- **The conversation id**, `SessionService.status(...).session_id`: the conversation the session is
  bound to, which a later session resumes. The worker answers it empty until the session's first turn
  mints one, and empty reads as `None`.
- **The whole condensed log**, `SessionService.get_log` with neither head nor tail. It is kept as
  the worker answered it and never truncated. A run's session lives one turn.

Each read is best effort (`_best_effort`). A `ProblemException` is logged at Warning and any other
error with its traceback. The value is then `None`, and the ending is unchanged. Only then is the
session stopped; a refused stop is logged at Warning. Because the id is read only here, a run lost
to a controller restart is recorded with none.

## The stop at the run's end

Every run that reached an environment ends in `_end_stop` before `run` answers, whatever the
outcome, `failed / start` included. It keys on the environment's live pod when the run ends:

- **The pod carries the overflow lease** (D283): the forced stop, whether the run picked the
  environment or started it, and whatever kind of run it was — the lease is the pod's, not the
  run's.
- **No lease, and the run started the environment**: the guarded stop.
- **No lease, and the run picked it**: nothing; the environment was running before the run.

Both stops first **hold once**. `_at_rest` waits (`ready`, `anchored=True`, on the wait's default
budget) until no lifecycle job is pending and the environment reads `running`, `stopped`, `error` or
`deleting`, so the stop judges an environment that has come up or come to rest rather than one
mid-transition. The lease is read again after the hold, so a pod an explicit restart rebuilt
meanwhile gets the guarded stop.

### The guarded stop

1. **It leaves the environment when something else is using it or nothing is left to do.** That
   means `stopped` or `deleting`; `error`, which keeps its evidence for the operator; claimed by
   another run; or `running` with a live read finding a working session other than the run's own. An
   environment that is gone, or whose live read fails, is left as it is.
2. **Otherwise it stops it.** That includes an environment still in transition when the hold ran
   out: an unbounded hold would keep a stuck start from ever ending the run.

An attached terminal is not use (D269), so an operator's idle session does not keep a run-started
environment up.

### The forced stop

`_forced_stop` stops the environment whatever its sessions, in `error` too. It leaves only one that
is already `stopped`, `stopping` or `deleting`, which records nothing, and one another run's claim
holds: that run's end stops it, so a leased environment is never stopped under a run still using
it. Just before the stop, a live read names every session but the run's own; a read that fails holds
nothing back and names none. The stop lands on the timer the lease names, through
`TimerService.record_forced_stop`, as its `lastForcedStop`: `stoppedAt`, `envId` and
`sessionsEnded`, that list empty when no other session was present and `null` when the read failed.
That is a write of its own, ahead of the run's outcome write. The controller records every forced
stop, and a client decides which to announce
([bot timers](../../../bot/docs/runtime/timers.md)). A timer deleted since its run took the lease
records nothing. A stop that fails records nothing either, and the lease stays on the pod for the
next run's end there, or the next controller start.

## The end

`run` logs how the run ended (`log_end`): a success and a skip at Info, a failure at Warning, with
the judged environments. The end carries the conversation id and the log beside the outcome.
`outcome_record(end, scheduled_for=…, started_at=…)` turns it into the contracts `TimerSuccess` or
`TimerFailure`. That one builder makes a timer's record and a prompt run's delivered one.

For a timer, `TimerScheduler._run` hands the record and `end.log` to `TimerService.finish`. In one
update, that writes `lastSuccess` or `lastFailure` and the log of its kind
([store.md](store.md#two-run-logs-beside-the-file-d281)), and clears `running`. A timer deleted
mid-run stays deleted, and its outcome and log are discarded. Deleting a timer does not cancel its
run in flight: that run finishes, ends its session and gets its stop. What a prompt run does
with its end is [prompt-runs.md](prompt-runs.md#the-end-delivered).

## A run that raises

`run` catches `Exception` around the whole run, since one run's fault must not reach its owner. An
error outside the endings above does not strand the run. It may come from the pick, a `report`, the
start, the settle, the turn (a result frame that does not parse, say), the session end or the
stop. `_settle_raised` settles the run from its `_Run`, which the steps fill in as they go: the
environment picked or started, the session created and not yet ended, and a stop still owed. It ends
a session still open, reading its conversation id and log first as above. It gives the environment
its `_end_stop` if that is still owed. The run ends `failed / controller-error` with the environment
and session it reached, either of which can be null.

Each of those two steps is `logged`: an error is logged with its traceback, and the next step still
runs. The stop is owed once the run has reached its environment: at the pick, or once
`EnvironmentService.start` has returned, as the started environment is reported only then, so a
start that raises is not stopped.

**A timer's record write that raises** is the scheduler's to handle. `TimerScheduler._run` retries
it once as `failed / controller-error`, carrying the run's conversation id and log, and that retry
is `logged` too. A share refusing every write leaves `running` set until the next boot pass records
it `controller-restarted`.

Cancellation is not an `Exception`: a cancelled run ends nothing it began, and its owner records
nothing ([schedule.md](schedule.md#shutdown)).
