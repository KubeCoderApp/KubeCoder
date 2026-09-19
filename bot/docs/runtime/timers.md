# Timers: the held set, the skip / failure message and the Timers screens

`TimerSet` (`timers.py`) holds every timer the fleet stream's timer channel has pushed since the
connect. The channel carries every timer of every project, whole and latest-wins, seeded on connect
with no end marker, plus a `timer-gone` per deletion
([controller-api.md](../../../docs/api/controller-api.md#the-timer-channel)). The bot never lists
timers: its client carries `delete_timer` and `run_timer` and nothing else of the family
([controller-client.md](controller-client.md)). The set is one store with two readers, as
`SessionSets` is: `EventRenderer` folds each `timer` / `timer-gone` frame into it
(`handle_timer` / `handle_timer_gone`), and the handler layer renders the Timers screens from it
(`bot_data["timers"]`).

## D271 — the bot announces a skip or a failure it watched happen, loud, and nothing else

The operator asked for a message whenever a run is skipped because the project's environments were
in use, and ruled that a failure is announced the same way and a successful run is not. Both are
fresh, untracked, loud and buttonless, sent through `_broadcast_fresh` to every allow-listed chat
([event-rendering.md](event-rendering.md)).

`TimerSet.observe` adopts a pushed timer, replacing what was held, and answers the new
`lastFailure` when it differs from the held one as a whole record. That answer is what the renderer
broadcasts, so:

- only a new `lastFailure` announces. A success, a run starting and an occurrence consumed as
  overlap write no failure record, and say nothing;
- a timer seen for the first time announces nothing: every timer on a connect's seed and every
  timer created. Its record may carry runs that ended before the bot was reading, so a skip or a
  failure that landed while the bot was down is never announced. That is D225's accepted cost,
  the one `FleetView` takes for an environment ([fleet-view.md](fleet-view.md)).

## The seed replaces the held timers

`EventRenderer.seed` clears the set first, before the fleet fetch and before any seed `timer` frame
on the new connection is read; the stream seeds the timers itself, one frame each, after `seed`
returns. The channel's seed has no end marker, so the clear is what drops a timer deleted while the
stream was down, and it makes every timer the seed pushes a first sighting: a reconnect announces
nothing. The Timers screens follow the clear at once — every list empties and every detail or
confirm becomes the list — and each seed frame refills them. A detail open across a reconnect
therefore lands on the list, since nothing tells a timer deleted in the gap from one whose frame is
still to come.

## The words

`render.timer_reason(failure, labels)` is the one rendering of a reason, shared by the broadcast
and the detail screen:

| Reason | Words, with the record's `envId` / without |
| --- | --- |
| `in-use` | every environment was in use |
| `no-environment` | the project has no environment |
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
`… and N more`. The headline ends in `:` when lines follow. The broadcast reads
`⏭ Timer skipped` or `❌ Timer failed`, then `: <title> · <repo> — <reason>`. An environment is
named by the display label of the env the bot holds, else by its env id.

## The Timers screens follow the channel

The Timers list, a timer's detail and its delete confirm are claims in `BotState`, its fourth
dimension: a `TimerClaim` keyed by message ([event-rendering.md](event-rendering.md)).
`_refresh_timer_screens` re-renders them off the held set:

- every list, on any `timer` or `timer-gone` frame, re-stashing its rows in the same act
  ([callback-data.md](callback-data.md), Form 3);
- a detail, on its own timer's frames;
- never a confirm, which shows nothing a frame changes;
- a detail or confirm whose timer the set no longer holds becomes the list, claimed as one.

A `timer-gone` for a timer the bot does not hold renders nothing. Run now re-renders nothing either:
the run's own frames move the detail. A confirmed delete lands on the list, which the timer leaves
with its `timer-gone`. The detail a tap opens fetches the fleet for its labels, as the capacity view
does, and resolves the timer only after that call, so a frame landing meanwhile is not rendered
over; the stream's re-render labels from the fleet the renderer holds.

## Times, icons and order

Every time reads in the timer's own zone — the `timezone` the resource echoes, the zone its `cron` is
read in — and names no zone, per the operator's ruling that the timezone is not surfaced: `03:00` on
the day it is now in that zone, `20 Sep 03:00` on another day, `20 Sep 2027 03:00` in another year.
So a `0 3 * * *` timer reads 03:00 wherever the operator is. The desktop's Timers view renders the
same instants the same way
([timers-view.md](../../../vscode-desktop/docs/timers-view.md)).

A row reads `{icon} {title} · {repo} · {next}`, the repo because two projects can hold a timer titled
alike. The icon is ⏳ while a run is in flight; otherwise the more recent record by `startedAt` — a
timer's runs never overlap — decides: ⏭ for a skip, ❌ for a failure, 🕒 for a success or a timer
never run. The list sorts by next run, soonest first, a timer with none last, then by title and id,
so an unchanged set keeps its row order and with it its generation token. The keyboards are in
[../ux/button-rows.md](../ux/button-rows.md), the detail's caps in
[../ux/length-budgets.md](../ux/length-budgets.md).
