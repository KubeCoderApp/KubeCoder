# Timers: the held set, the skip / failure and forced-stop alerts and the Timers screens

`TimerSet` (`timers.py`) holds every timer the fleet stream's timer channel has pushed since the
connect. The channel carries every timer of every project, whole and latest-wins, seeded on connect
with no end marker, plus a `timer-gone` per deletion
([controller-api.md](../../../docs/api/controller-api.md#the-timer-channel)). The bot never lists
timers: its client carries `delete_timer` and `run_timer` and nothing else of the family
([controller-client.md](controller-client.md)). The set is one store with two readers, as
`SessionSets` is: `EventRenderer` folds each `timer` / `timer-gone` frame into it
(`handle_timer` / `handle_timer_gone`), and the handler layer renders the Timers screens from it
(`bot_data["timers"]`).

## D271 — the bot announces a skip, a failure or a forced stop it watched happen, loud

The operator asked for a message whenever a run is skipped because the project's environments were
in use, and ruled that a failure is announced the same way and a successful run is not. An
environment started on a timer overflow slot is stopped when its run ends whoever was in it
([runs.md](../../../controller/docs/timers/runs.md#the-forced-stop)), and the operator ruled that
the bot says so when that stop ended someone's sessions: the controller records every forced stop on
the timer as `lastForcedStop`, and the bot alone decides which to announce. All three messages are
alerts — fresh, untracked, loud and buttonless, sent through `messaging.send_alert` to every alerts
chat ([event-rendering.md](event-rendering.md)).

`TimerSet.observe` adopts a pushed timer, replacing what was held, and answers a `TimerNews`: the
new `lastFailure` when it differs from the held one as a whole record, save a one-off's with a retry
still to come ([D305](#d305--a-one-offs-retries-alert-once-as-they-run-out)), and the new
`lastForcedStop` when it differs from the held one and its `sessionsEnded` is not empty — a list
naming sessions besides the run's own, or `null` when they could not be listed. That answer is what
the renderer alerts on, both from one frame when a slow drain coalesced the forced stop's commit
with the run's outcome, so:

- only such a `lastFailure` or such a `lastForcedStop` announces. A success, a run starting, an
  occurrence consumed as overlap, a one-off's failure a retry follows, and a forced stop of an
  environment nobody else was in say nothing;
- a timer seen for the first time announces nothing: every timer on a connect's seed and every
  timer created. Its records may carry runs and stops that happened before the bot was reading, so a
  skip, a failure or a forced stop that landed while the bot was down is never announced. That is
  D225's accepted cost, the one `FleetView` takes for an environment
  ([fleet-view.md](fleet-view.md)).

## D305 — a one-off's retries alert once, as they run out

A one-off's failed or skipped scheduled run is retried hourly, three times, before the one-off is
held in the error state
([D304](../../../controller/docs/timers/schedule.md#d304--a-one-offs-failed-run-is-retried-then-held-in-the-error-state)).
The operator ruled that such a one-off alerts as it enters the error state, not on a failure a retry
still follows: one fault would otherwise send four alerts an hour apart, and the Timers screens
already show a pending retry by its number and time. `observe` drops a new `lastFailure` whose frame
carries a `retryAt`, and flags one whose frame turns `inError` true from a held `false` as the
failure that used the retries up (`TimerNews.retries_used_up`), which closes its alert with a line
saying so (below). The controller lands a failure and the retries it leaves in one write, so the
frame carrying the new `lastFailure` carries its `retryAt` and `inError` too ([the timer
channel](../../../docs/api/controller-api.md#the-timer-channel)).

Every other failure alerts as D271 has it, with no closing line: a cron timer's, and a one-off's run
now that fails with no retry pending, in the error state or out of it. A run now that fails while a
retry is pending announces nothing, since a retry is still to come.

## The seed replaces the held timers

`EventRenderer.seed` clears the set first, before the fleet fetch and before any seed `timer` frame
on the new connection is read; the stream seeds the timers itself, one frame each, after `seed`
returns. The channel's seed has no end marker, so the clear is what drops a timer deleted while the
stream was down, and it makes every timer the seed pushes a first sighting: a reconnect announces
nothing. The Timers screens follow the clear — a live list empties and a live detail or confirm backs
out to the list — and the seed frames refill them. A detail open across a reconnect
therefore lands on the list, since nothing tells a timer deleted in the gap from one whose frame is
still to come.

## The words

`render.timer_reason(failure, labels)` is the one rendering of a reason, shared by the alert
and the detail screen:

| Reason | Words, with the record's `envId` / without |
| --- | --- |
| `in-use` | every environment was in use |
| `no-environment` | the project has no environment a run may take |
| `no-capacity` | no capacity to start an environment |
| `start` | could not start {env} / could not start an environment |
| `worker-unreachable` | could not reach the worker in {env} / could not reach the worker |
| `timeout` | timed out in {env} / timed out |
| `turn-error` | the turn ended in an error in {env} / the turn ended in an error |
| `controller-restarted` | lost to a controller restart in {env} / lost to a controller restart |
| `controller-error` | the controller hit an unexpected error in {env} / the controller hit an unexpected error |

A skip names no environment: the judged lines under it do. A failure names the environment the run
reached only when the record carries one, which a `controller-restarted` or `controller-error`
record need not. A `timeout` states no duration, since nothing on the record bounds the run timeout.

`render.timer_judged_lines` adds `• <env>: <detail>` for each environment a record judged — any
record with a non-empty `judged`, so a `start` failure lists its environment too — with the
controller's own detail clamped at 200 rendered characters, five lines at most and then
`… and N more`. The headline ends in `:` when lines follow. The alert reads `⏭ Timer skipped` or
`❌ Timer failed`, then `: <title> · <repo> — <reason>`, and the failure that put a one-off in the
error state closes it with `Its retries are used up: it runs again only on Run now.` An environment
is named by the display label of the env the bot holds, else by its env id.

`render.timer_forced_stop_notification` is the forced-stop alert, in the operator's words: `⏰
<title>: stopped <env> after its run. It was started on an overflow slot, which is always freed
when the run ends. Sessions ended: <s1>, <s2>.` — the joined names clamped at 1000 rendered
characters, keeping the start. When the sessions could not be listed, the last sentence reads `Its
sessions could not be listed; any you had open there have ended.` The environment is named as
above.

## The Timers screens follow the channel

The Timers list, a timer's detail and its delete confirm are `TimersView`s of the live message
([live-message.md](live-message.md)), and the stream's repaint renders them off the held set
([event-rendering.md](event-rendering.md)):

- the list, on any `timer` or `timer-gone` frame, re-stashing its rows in the same act
  ([callback-data.md](callback-data.md), Form 3);
- a detail, on its own timer's frames;
- never a confirm, which shows nothing a frame changes;
- a detail or confirm whose timer the set no longer holds backs out to the list.

A `timer-gone` for a timer the bot does not hold renders nothing. Run now re-renders nothing either:
it makes the tapped detail the live message as it stands, and the run's own frames move it. A
confirmed delete lands on the list, which the timer leaves with its `timer-gone`. The detail a tap
opens fetches the fleet for its labels, as the capacity view does, and resolves the timer only after
that call, so a frame landing meanwhile is not rendered over; the stream's repaint labels from the
fleet the renderer holds.

## Times, icons and order

Every time reads in the timer's own zone — the `timezone` the resource echoes, the zone its `cron` is
read in — and names no zone, per the operator's ruling that the timezone is not surfaced: `03:00` on
the day it is now in that zone, `20 Sep 03:00` on another day, `20 Sep 2027 03:00` in another year.
So a `0 3 * * *` timer reads 03:00 wherever the operator is. The desktop's Timers view renders the
same instants the same way
([timers-view.md](../../../vscode-desktop/docs/timers-view.md)).

A row reads `{icon} {title} · {repo} · {next}`, the repo because two projects can hold a timer
titled alike. The icon is ⏳ while a run is in flight, else ⛔ for a one-off in the error state;
otherwise the more recent record by `startedAt` — a timer's runs never overlap — decides: ⏭ for a
skip, ❌ for a failure, 🕒 for a success or a timer never run. A one-off's pending retry reads
`retry <failedRuns> at <time>` for its next run, on the row and on the detail's `Next run:` line,
the time read from `retryAt`: while that is set, `failedRuns` is the retry's number. The count of
three is not on the wire, so nothing says "of 3". A one-off in the error state reads `in error` on
the row in place of its next run, and its detail adds
`⛔ In error. Its retries are used up: it runs again only on Run now.` under the next run. A retry in
flight reads as any run in flight, with no retry number and `no next run`. A timer's detail shows
its run in flight as `⏳ Running since <time>`, or, while the run waits for an environment slot
(`running.queuedUntil`), `⏳ Queued until <time> — waiting for an environment slot`; the row keeps
the in-flight icon either way. The list sorts by next run, soonest first, a timer with none last,
then by title and id, so an unchanged set keeps its row order and with it its generation token. The
keyboards are in [../ux/button-rows.md](../ux/button-rows.md), the detail's caps in
[../ux/length-budgets.md](../ux/length-budgets.md).
