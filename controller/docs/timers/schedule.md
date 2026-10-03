# The timer loop: passes, run now, retirement and the boot pass

`TimerLoop` and `TimerScheduler` (`timer_scheduler.py`) turn stored timers into runs. What one run
does is [runs.md](runs.md), and the store they write through is [store.md](store.md). The wire-level
rules are the contract's ([How a timer runs](../../../docs/api/controller-api.md#how-a-timer-runs)):
when a timer is due, what consuming an occurrence writes, the overlap rule, run now and one-off
retention. This doc is the mechanism behind them.

## One pass a minute, behind the boot roll

`TimerLoop` is an `asyncio` task, not a daemon thread, because a run drives the shared async worker
client ([startup-and-daemons.md](../architecture/startup-and-daemons.md)). It ticks once a minute
(`TICK`), since cron's resolution is the minute. A pass that raises is logged, and the loop carries
on.

`start(after=roll)` is handed the boot upgrade roll's task, and the loop's first act is to wait for
it. It waits with `asyncio.wait`, so cancelling the loop never cancels the roll. The roll restarts
every running environment whose pod an earlier deployment stamped
([upgrade-roll.md](../lifecycle/upgrade-roll.md)), and a run started under it would lose its pod
mid-turn. An environment on a timer overflow lease was already stopped before the roll was spawned
([runs.md](runs.md#a-scheduled-run-may-start-above-the-cap-on-a-lease-d283)). The loop then runs the
boot pass it was built with, then its first tick. The boot pass is `PromptRunner.recover` over every
owner's pass in turn: this doc's, then the prompt runs'
([prompt-runs.md](prompt-runs.md#the-standalone-boot-pass)). Both composition roots hand it to
`TimerLoop` as `partial(prompt_runner.recover, timer_scheduler.recover, standalone_runs.recover)`.

## A pass consumes occurrences; each run is a task

`tick_once` reads the clock once and calls `TimerService.run_pass(now)` off the loop. For each
timer, one `TimerStore.update` decides and commits under the lock (`_consume`). `due_occurrence`
answers the latest occurrence at or before now, including one falling exactly at now. It counts
occurrences the way the DST rule does ([store.md](store.md), D272). After downtime, then, at most
one missed occurrence runs, and the ones before it are consumed with it.

That one write moves `lastScheduledFor`. With no run in flight it also sets `running`:
`scheduledFor`, `startedAt`, and `startedEnvironment: false`. `run_pass` answers the timers whose
`running` it set, and each becomes a task of its own (`_run(timer, scheduled=True)`), so a long turn
never holds the tick. `_run` hands the timer's prompt to the runner ([runs.md](runs.md)), naming the
timer as the scheduled firing, which alone may take an overflow slot and wait for a slot. It fills
`running` in from each report: `queuedUntil` while the run waits for a slot, then the environment,
whose report clears `queuedUntil`, then the session. It records the end.
The pass then retires expired one-offs (below).

**Overlap.** An occurrence due while `running` is set is consumed and nothing more.
`lastScheduledFor` moves, so the commit publishes and a client's `nextRunAt` stays right. But
nothing lands in `lastSuccess` or `lastFailure`, so nothing is announced. The consume is logged at
Info.

**Run now.** `POST /timers/{timerId}/run` calls `TimerScheduler.run_now`, which calls
`TimerService.run_now`. That is one `TimerStore.update` whose change (`_start_run`) sets `running`
only when none is set. So the `409` "has a run in flight" is decided under the lock, against the
before image. The run is scheduled for the moment of the request, and `lastScheduledFor` does not
move: a pending one-off still fires at its `at`, and an occurrence falling due during the run is
consumed by the overlap rule. The route is `async def` and spawns `_run(timer, scheduled=False)` on
the event loop, so a run now never takes an overflow slot and never waits for one; the run waits in
the runner for the boot pass (below).

**Retirement.** A one-off whose occurrence is consumed is kept for `ONE_OFF_RETENTION` (seven days)
after its last run ends, so its outcome stays readable. The last run's end is the later `endedAt` of
its two records, else `lastScheduledFor`, so a run now restarts the week. `TimerService.retire`
deletes through `TimerStore.delete` with the expiry check (`_expired`) made under the lock. So a run
that starts meanwhile keeps the timer, and the delete publishes `timer-gone`. A cron timer, a
one-off still ahead and a timer whose run is in flight are never retired.

## The boot pass

A controller restart loses every run in flight. A run is a task of the old process, and nothing
re-attaches to it. `TimerScheduler` captures the lost runs, every stored timer with `running` set,
at construction, before anything in this process has run. So a timer deleted during the roll still
gets its cleanup.

`TimerScheduler.recover()` runs after the roll wait and before the first tick. A tick first would
read those `running` records as runs in flight and consume every occurrence as overlap. For each
lost run it:

1. records `failed / controller-restarted` through `TimerService.finish`, which clears `running`.
   The record has no conversation id, which is read only as a run ends its session, and no log;
2. ends the run's session if one was recorded (`PromptRunner.end_lost_session`). A crash or OOM
   restart leaves the env pod and the session alive, while a pod the roll restarted holds it no
   more. `not-found` or `conflict` from the stop means the session is gone, and is logged at Info;
3. claims the environment if the run had started it (`running.startedEnvironment`), through
   `PromptRunner.lost_run_stop`, and spawns the [guarded stop](runs.md#the-guarded-stop) that call
   answers as a task that holds the claim. The roll may just have restarted that environment, so it
   can still be coming up. One on an overflow lease the startup pass has already stopped, and the
   guarded stop leaves a stopped one as it is.

Each of the first two steps is `logged` for each lost run: one that raises, say a `finish` the
share refuses, is logged with its traceback, and that run's later steps and every other lost run
still run. `recover` returns once every lost run is handled; the guarded stops run on as tasks.
`PromptRunner.recover` then runs the prompt runs' pass, each pass `logged` in turn, and opens the
runner's gate in a `finally`: no run of either kind picks before then
([runs.md](runs.md#the-runner-knows-no-timer)). A lost run's timer reads `running` until `recover`
has recorded it, so its run now answers `409` until then.

## Shutdown

The lifespan's teardown stops the loop after the watch and the two thread loops, and ahead of the
worker clients a run drives
([startup-and-daemons.md](../architecture/startup-and-daemons.md#shutdown)). `TimerLoop.stop`
cancels the tick, then every task the scheduler spawned: runs and boot-pass stops. A cancelled run
records nothing and ends no session. Its `running` stays set, and the next process's boot pass
records it as `controller-restarted`.
