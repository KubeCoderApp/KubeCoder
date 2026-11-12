# The timer store and its route families

A **timer** is a prompt the controller runs on a schedule, in one of a project's environments. This
doc covers how the controller holds timers: how a timer names its project, the file on the share
and the run logs kept beside it, the create rule, the zone `cron` is read in, and how every change
reaches the fleet stream. The
resource, the routes and their status codes are the contract's
([controller-api.md](../../../docs/api/controller-api.md#timers--per-project-scheduled-prompts)).
Turning a stored timer into runs is [schedule.md](schedule.md), and one run is [runs.md](runs.md).

## A timer belongs to a project, compared by slug

`repo` (`owner/Name`) names the project, and every comparison goes through `timers.project_slug`,
which is `naming.slugify`: the key an env-id is built from. So a case-different reference names the
same project, and a project needs no environment for a timer to exist. The fleet list's `?repo=`
compares slugs too.

The environment-scoped family names no repo. `TimerService._env_project` reads the project from the
environment's own `metadata.json` record, and a timer of any other project is out of scope: a `404`,
the same as a timer that does not exist, never a `403`. The whole family rides one self-action,
`timers` ([auth.md](../architecture/auth.md#the-self-action-guard-is-default-deny)), and has no
run-now twin.

## One file on the share, read once

`TimerStore` (`timer_store.py`) holds every timer of the deployment in `<zfs>/system/timers.json`,
`{"timers": [...]}` in creation order, beside the other small deployment-wide files
([storage-and-metadata.md](../state/storage-and-metadata.md)). The file is deployment-wide rather
than under a project's `<slug>/` directory because a timer's project may have no environment, and
the fleet-wide list is then one read.

The file is read **once**, at construction. From then on the process's copy is authoritative: the
controller is a single replica, so every write goes through this instance. Reads are in memory, so
the list and get routes answer on the loop. A write — `add`, `delete(timer_id, in_scope)`,
`update(timer_id, change)` or `record_run` (below) — is a whole-file read-modify-write under one
lock, persisted tmp-then-replace, and runs off the loop.

- **`update` and `record_run` are the scheduler's writes.** `update` hands back `(before, after)`
  and commits nothing when the change leaves the timer as it was. A timer deleted meanwhile answers
  `None` (`record_run`: `False`) and stays deleted, so a run that finishes after its timer's delete
  cannot bring the timer back. A forced stop's `lastForcedStop` lands through `update`
  (`TimerService.record_forced_stop`), in a commit of its own ahead of the run's outcome, so a timer
  deleted since its run took the overflow lease records nothing
  ([runs.md](runs.md#the-forced-stop)).
- **`delete` takes its scope as a predicate evaluated under the lock.** That makes the env family's
  project check, and the one-off retirement's expiry check, one step with the delete.

`StoredTimer` is the wire `Timer` without three fields — `nextRunAt`, computed on every read by
`next_occurrence`, `inError`, computed from `failedRuns` (`in_error`), and `timezone`, echoed from
the deployment — and with one the wire never carries: `runningScheduled`, whether the run in flight
is the scheduler's own firing rather than a run now
([schedule.md](schedule.md#d304--a-one-offs-failed-run-is-retried-then-held-in-the-error-state)).
`TimerService.project` builds the wire shape. A field a later version added defaults so an older
file still reads: `lastForcedStop`, `failedRuns`, `retryAt` and `running.queuedUntil` (`running`
being the wire `TimerRunning` itself) to `null`, and `runningScheduled` to `false`, so a run in
flight under a build without it is recorded as a run now. The next write of the timer adds it. A
one-off's retry state is fields of the timer, never of a run record: the records are the contracts
package's models, which forbid an unknown field, so an older build reading a file that carries a new
field inside one would drop the whole timer, where `StoredTimer` ignores one at its own level.

**An unreadable file refuses every write, on the minted-credential store's rule**
([client-credentials.md](../architecture/client-credentials.md)). An absent file is no timers. A
file that is present and yields no timer list is logged at `error` and reads as no timers. Every
write then raises `TimerStoreUnreadable`, which the routes answer `409 conflict` ahead of any `404`,
for the life of the process, rather than persist an empty set over timers still on disk. Startup is
never refused. One entry that does not read is dropped with an error naming it, and the next write
leaves it out.

## Two run logs beside the file (D281)

A timer keeps the condensed log of the run behind `lastSuccess` and of the one behind `lastFailure`.
Both are read through the timer (`GET /timers/{timerId}/log`), never through the run's session. The
operator ruled that the log stays with the timer's status, because the session is the wrong place to
look after the run. The run ends its session, which deletes the session's log and frees its name
for the next session ([headless-engine.md](../../../worker/docs/sessions/headless-engine.md)). A
log per record means a failure's log survives the next success.

```
<zfs>/system/timer-logs/<timerId>-success.json   # {"startedAt", "endedAt", "lines": [...]}
<zfs>/system/timer-logs/<timerId>-failure.json
```

The logs sit beside `timers.json`, never inside it. That file is held in memory and rewritten whole
on every commit, and a log has no cap: it is stored as the worker answered it
([runs.md](runs.md#ending-the-session)).

- **`record_run(timer_id, kind, change, log)` is a run's end.** Under the lock, it writes the kind's
  log tmp-then-replace, then the `timers.json` commit that lands the record. A `None` log, from a
  run that left none, removes the kind's file instead. A timer deleted meanwhile answers `False`, and
  no log is written.
- **A log names its record's run** by the record's `startedAt` and `endedAt`. The two files are not
  replaced as one, so `run_log` reads a log that names another run as none. A refused `timers.json`
  write after the log write costs the previous record of that kind its log: a record never reads
  another run's log.
- **`delete` removes both files** before its commit. So every deletion takes them: both route
  families and one-off retirement.
- **The read is one step under the lock.** `TimerService.log(timer_id, kind)` answers the contracts
  `TimerLog` from `run_log`, which reads the record and its log together. With no kind it reads the
  later record by `startedAt` (`latest_record`): a timer's runs never overlap, so the later start is
  the last run. The MCP `list_timers` row follows the same rule.

## The create rule is shared, not copied

`TimerService.create` reuses the rules other routes already apply. `repo` goes through
`environment_service.require_repo_format`, the rule every surface-① body naming a repository
applies. The trimmed `title` goes through `rename_service.require_display_name`, the display-name
rule of `rename`, except that an empty title is refused rather than read as a clear. The full list
of `422` rules is the contract's.

`cron` goes through `timer_store.cron_expression`. The expression must be five fields with no random
(`R`) or hashed (`H`) field, because a drawn value would make an occurrence something other than a
function of the stored expression. It must be valid to croniter and fire at least once, and it is
stored with single spaces. `StoredTimer` applies the same function when the store reads the file. So
a stored entry is held to the create rule, and one the projection could not evaluate is dropped at
the read. Without that, the fleet stream's connect seed, which projects every timer, would refuse
startup.

## `cron` is read in the deployment's zone

`TimerService` resolves `config.timezone` once, at construction (`resolve_timezone`). The key is an
unvalidated operator pass-through ([config-model.md](../config/config-model.md)). So a name
`zoneinfo` cannot resolve falls back to UTC with an error log rather than refusing startup, and
every read's `timezone` is the zone in effect. `at` carries its own offset, is stored in UTC and is
unaffected by the zone.

## D272 — a cron timer crosses a DST change as Vixie cron does

The operator ruled that timers follow Vixie cron(8) across a clock change, and the rule is taken
whole, wildcards included. croniter alone, walked against the zone-aware clock, runs a fixed-time
timer in both passes of the hour the autumn change repeats. The rule and its examples are the
contract's ([`Timer`](../../../docs/api/controller-api.md#resource-timer)). A cron is **fixed-time**
unless its minute or hour field starts with `*` (`_follows_wall_clock`). A fixed-time match the
clock skips runs once, at the first minute after the skip, and one the clock repeats runs in the
first pass only. A wildcard cron follows the wall clock: both passes, and nothing in a skip.

`next_occurrence` and `due_occurrence` therefore walk croniter's matches as **naive wall-clock
readings** and map each one to its UTC instants with `_instants`. `_folds` reads a reading under PEP
495's `fold=0` and `fold=1`: the two are equal on an ordinary reading, ascending on a repeated one
(its two passes), and descending on a skipped one. A skipped fixed-time match steps forward a minute
at a time to the first reading that reads back, which is 03:00 in Europe/Amsterdam.

- **Each walk starts one repeat-length out** (`_repeat_length`). A match in a repeated interval can
  precede the base's reading in wall time and still have its second pass after the base, so the
  forward walk starts one repeat-length before the base's reading. The backward walk starts one
  repeat-length after now's reading, plus 1 µs because croniter's `get_prev` answers strictly
  before its base, so a match falling exactly at now counts. Each walk stops once its monotone
  bound passes the best candidate: a match's first instant going forward, its last going back.
- **Both searches share `_instants`**, so the latest occurrence at or before now is never earlier
  than the timer's first occurrence, and `due_occurrence` needs no clamp against it.
- **Skipped matches landing on one minute share one run.** `lastScheduledFor` is a single instant,
  so on the spring night `0 1-3 * * *` runs at 01:00 and 03:00.
- **A cron can have no occurrence.** When every match within `SEARCH_HORIZON` (50 years, croniter's
  own bound between two matches) falls where the clock skips, `next_occurrence` answers `None`: the
  timer reads `nextRunAt: null` and never comes due. Only a wildcard cron can get there, because a
  fixed-time match always maps to an instant. The create rule's "never fires" check is croniter's
  own (above) and does not catch such a cron.

## Every commit is a timer frame

The store has one observer (`TimerStore.observe`). It is handed the set as it stands, then every set
`_commit` writes, each call under the store lock, so it sees commits in order. `TimerService`
observes its store from construction on and hands `FleetStreamHub.publish_timers` the whole
projected set. The hub's own per-id gate picks out what moved
([fleet-stream.md](../surfaces/fleet-stream.md#the-timer-channel)).

So no write publishes for itself: every path through `_commit` publishes, and a write that changes
nothing publishes nothing. The observer runs under the store lock, so it must not block and must
never write the store. Both composition roots build the service after the fleet hub, because
constructing it seeds the hub with every stored timer.
