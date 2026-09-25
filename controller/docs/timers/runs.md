# One timer run

What `TimerScheduler._run` does with one started run, from picking an environment to writing the
record. The outcome each step yields, and what the record carries, are the contract's ([How a timer
runs](../../../docs/api/controller-api.md#how-a-timer-runs) and its reason table). This doc is the
mechanism, and why it has this shape. The pass that starts a run is [schedule.md](schedule.md).

## D268 — a run never waits for an environment

A run takes its project's first **available** environment, else starts a stopped one, else is
skipped. It never queues for an environment to come free and is never retried, because the operator
prefers a skip to a wait. The skip consumes its occurrence and says why in `lastFailure`, and the
timer's next occurrence is its next chance. An environment the run started is stopped again
afterwards, under a guard. The run works in the environment's own checkout, the working tree its
sessions share, which is why "available" means nothing is using it, as the environment's own worker
judges use ([D269](../../../worker/docs/sessions/working.md)).

## The pick

Picks run under `_pick_lock`, so the runs one pass starts pick in the order it started them.
`_candidates` lists the project's environments: the fleet list filtered by `project_slug`, ordered
by `visible_name_key` over the display name, else the env id. That key is the contracts package's
shared rule, and the bot orders its env list by it too
([shared-rules.md](../../../packages/kubecoder-contracts/docs/shared-rules.md)). `_pick` takes the
first candidate that both checks below clear. Every candidate passed over lands in the record's
`judged` list with the check's detail.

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
read serves the re-check after a start and the guarded stop.

## Claims

The pick records a claim in `_claims` (env id → the run's `_Claim`, compared by identity) before
`_pick_lock` is released. Every other pick honours a claim, whatever the worker reports: a freshly
created headless session reads idle until its prompt is sent, so a live read alone would let two
runs take one environment. A claim belongs to one run, not to its timer. So a timer's next run can
start while the boot pass's guarded stop of its lost run still holds that run's environment. A run's
claims are released when it ends. `_claims` is touched on the event loop only.

## Starting a stopped one

When `_pick` finds nothing, `_pick_stopped` claims the first candidate it may start, still under the
lock. That candidate must be `stopped`, in `normal` mode and unclaimed, with no recorded error. The
error is read off the record (`MetadataStore.read(...).has_error`), because a stopped env derives no
`running` to imply there is none.

An environment another run is starting is that run's claim. Without the claim it would be started
twice, because `start` submits a new bring-up for any environment not yet `running`. With no
candidate to start, the run is `skipped / in-use`, carrying every judged environment.

`_start` releases the lock before it calls `EnvironmentService.start` off the loop. That call's own
`check_admission` runs before any side effect, so its `admission-blocked` refusal is the capacity
probe, giving `skipped / no-capacity`; any other refusal is `failed / start`.

An accepted start writes `running.envId` and `startedEnvironment: true` straight away, so the boot
pass can find an environment a lost run started. It then holds on `EnvWaitService.hold(settled,
DEFAULT_WAIT_MS, anchored=True)`: the wait a `?wait=settled` start gets, anchored to the bring-up
this start scheduled. An environment that does not settle within that budget, or settles `error` or
`stopped`, is `failed / start`, naming that environment alone. A settled one is judged again,
`_unavailable` and the live read both. If something took it meanwhile, the run is `skipped / in-use`
and names it, its judged entry replaced in place with `after its start: <detail>`.

## The turn

`_drive` runs the standard headless plumbing in process, on the same `SessionService` calls the
headless routes proxy:

1. `create_headless`, with the timer's `model` and `reasoningEffort` and nothing else;
2. `send` of the prompt;
3. a walk of `response`, the worker's SSE passed through, to the terminal `result` event
   (`sessions.read_result`, which the nudges' watches read with too).

A stream that ends short of the result, or drops at the transport, is reopened after `REOPEN_DELAY`
(1 s) at the last log `offset` read, so lines already seen are not read again.
`timers.runTimeoutMinutes` bounds the send and the walk (`asyncio.timeout`); the pick and a start do
not count against it. On expiry the run interrupts the turn. The session is ended in every outcome
that created one, so no run leaves a session behind for the worker's idle reaper.

A result carrying `isError` or `interrupted` is `failed / turn-error`: an interrupt the run did not
make is someone else's. A refused session call of type `worker-unreachable` or `conflict` is `failed
/ worker-unreachable`, since `conflict` there means the environment stopped under the run. Any other
refusal is `failed / turn-error`. The result text is clamped to `RESULT_LIMIT_BYTES` (4096) of
UTF-8, keeping its tail behind a `…` that the limit counts. The clamp is the timer's own constant,
because the store, every read and every frame carry the text.

## The guarded stop

Every run that started its environment ends in `_guarded_stop` before its record, whatever the
outcome, `failed / start` included. The stop does three things:

1. **It holds once.** `_at_rest` waits (`ready`, `anchored=True`, on the wait's default budget)
   until no lifecycle job is pending and the environment reads `running`, `stopped`, `error` or
   `deleting`, so the stop judges an environment that has come up or come to rest rather than one
   mid-transition.
2. **It leaves the environment when something else is using it or nothing is left to do.** That
   means `stopped` or `deleting`; `error`, which keeps its evidence for the operator; claimed by
   another run; or `running` with a live read finding a working session other than the run's own. An
   environment that is gone, or whose live read fails, is left as it is.
3. **Otherwise it stops it**, first dropping the pending nudges owed to its sessions, as the stop
   route does ([nudges.md](../surfaces/nudges.md)). That includes an environment still in transition
   when the hold ran out: an unbounded hold would keep a stuck start from ever recording.

An attached terminal is not use (D269), so an operator's idle session does not keep a timer-started
environment up.

## The record

`TimerService.finish` writes `lastSuccess` or `lastFailure` and clears `running` in one update. A
timer deleted mid-run stays deleted and its outcome is discarded. Deleting a timer does not cancel
its run in flight: that run finishes, ends its session and gets its guarded stop. A skip is logged
at Info and a failure at Warning, each with the judged environments.

## A run that raises

`_run` catches `Exception` around the whole run, since one run's fault must not reach the loop. An
error outside the endings above — in the pick, a `running` write, the start, the settle, the turn (a
result frame that does not parse, say), the session end, the guarded stop, or the record write
itself — does not strand the timer. `_settle_raised` settles the run from its `_Progress`, which the
steps fill in as they go: the environment picked or started, the session created and not yet ended,
and a guarded stop still owed. It ends a session still open, gives the guarded stop if it is still
owed, and records `failed / controller-error` with the environment and session the run reached,
either of which can be null.

Each of those three steps is `_logged`: an error is logged with its traceback, and the next step
still runs. So a refused record write is retried once, as `controller-error`, and a share refusing
every write leaves `running` set until the next boot pass records it `controller-restarted`. The
stop is owed only once `EnvironmentService.start` has returned, as `startedEnvironment` is written
only then, so a start that raises is not stopped. Cancellation is not an `Exception`: a run the loop
cancels records nothing ([schedule.md](schedule.md#shutdown)).
