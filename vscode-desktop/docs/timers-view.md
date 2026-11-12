# The timers view

The third view in the container, `kubecoderDesktop.timers`, between the environment view and
capacity by its place in the manifest's list: one row per timer of every project, with Run Now and
Delete on the row. `TimersTree` and `TimerVerbs` in `extension.ts` hold it; `lib/timers.ts` is what
one timer looks like as a row. Creating a timer is not here: a prompt is authored with `kc timer` or
the MCP adapter.

## Rows off the timer channel, fetched from nothing

`FleetStore` holds the timers beside the environments and their session sets
([fleet-state.md](fleet-state.md)): `applyFrame` folds a `timer` frame in whole and drops the timer a
`timer-gone` names. They live and die with the seed and the clear exactly as the session sets do,
because the connection a seed belongs to re-sends every timer, one frame each: a timer deleted while
the window was not listening is gone once the seed's frames have drained. A `timer-gone` for a timer
the store does not hold moves nothing — a timer created and deleted before the window drained reaches
it as the `timer-gone` alone. Nothing fetches or polls.

The view re-renders whole on every store change but a `sessions` one: its hovers name environments by
the environment view's label, so a `state` or `gone` change can move one. The other readings of the
fleet skip the timer changes — no environment row, capacity figure or attachment probe is a function
of a timer.

## The day changing re-renders it too

A row and its hover show a time on the current day without its date, so the view must redraw when
the day changes in a timer's zone. That zone is the controller's, not necessarily the desktop's.
Nothing on the stream announces the change, so without a redraw of its own a quiet window would show
a days-old `03:00` as today's. `TimersTree` renders off the extension's clock (`lib/clock.ts`), and
every `refresh()` arms a **day watch**. `timersDayChange` finds the first instant after now at which
any held timer's zone is on another day: midnight, or the jump that skips it, found by bisection
over the next two days. The watch holds one clock timer, armed for that instant but never for more
than `TIMERS_DAY_CHECK_MS` (60 s) at once. Each firing re-reads the wall clock, because the clock's
timers can stop while the machine sleeps, so a machine that slept through midnight redraws when it
wakes.

The watch keeps no stored day. It redraws once the clock reads the change, and that redraw is a
`refresh()` that arms the next watch, as a fleet-driven one does. A change in the set of zones is
therefore followed. The watch holds a timer only while the store holds timers, and drops it on
dispose.

Rows are listed by title, then repository, then timer id, so a row stays where the operator last saw
it: an order by next run would move a cron timer's row every time it ran. The row's `id` is the timer
id, which keeps the row a frame replaced where it was.

## A row

The label is the title; the description is `repo · next run`, the repository because two projects
can hold a timer titled alike. While the timer's run waits for an environment slot
(`running.queuedUntil` set), the next run gives way to `Queued until 03:30 — waiting for an
environment slot`; the icon stays the in-flight one. Every time reads in the timer's own zone and
names none, exactly as the bot's Timers screens do ([the bot's
rule](../../bot/docs/runtime/timers.md#times-icons-and-order)): `03:00`, `20 Sep 03:00`, `20 Sep
2027 03:00`, or `no next run` when `nextRunAt` is null. The month's name is this module's own, since
a locale's abbreviations differ across ICU versions. A zone the host's time-zone data does not carry
reads as UTC, as `kc timer list` does.

A one-off's retries read in the bot's words
([D304](../../controller/docs/timers/schedule.md#d304--a-one-offs-failed-run-is-retried-then-held-in-the-error-state)).
A pending retry is the next run as `retry 2 at 04:00`, its number and its time read from
`failedRuns` and `retryAt`. A one-off in the error state has no next run and reads `in error` in its
place; a queued run now of it still reads `Queued until …`. A retry in flight reads `no next run`
under the spinner, as any run in flight with no next occurrence does.

| Icon | When |
| --- | --- |
| `sync~spin`, `charts.blue` | a run is in flight — the blue the environment rows' in-motion statuses wear |
| `circle-slash`, `charts.red` | a one-off is in the error state: its retries are used up |
| `warning`, `charts.yellow` | the last failure is a skip and started after the last success |
| `error`, `charts.red` | the last failure is a failure and started after the last success |
| `clock`, `icon.foreground` | otherwise: a success is the latest run, or the timer never ran |

The two records are compared as instants, since their offsets need not agree.

The hover says what the row does not, in the bot detail's order: the title and repository, the
schedule, the next run, `In error. Its retries are used up: it runs again only on Run Now.` for a
one-off in the error state, the run in flight and where — or, while it waits for a slot, the same
`Queued until …` line in its place — then the last success and the last failure kept apart, the
failure in the bot's words for its reason and with **every** environment the run judged, uncapped —
a hover has no length ceiling. An environment is named by the label this window holds for it, else
its env-id. The extension updates itself on its own clock, so it can meet a controller recording a
reason newer than its words: that one reads as its slug. The hover is built out of wire text and so
is not flagged `supportThemeIcons`
([environment-rows.md](environment-rows.md#the-hover-is-not-an-icon-bearing-string)).

## The verbs

The row's `contextValue` is `kubecoderTimer`, then `run` while no run is in flight, then `delete`
([row-actions.md](row-actions.md) has the mechanism). Run Now (`$(play)`, `inline@1`) is absent while
a run is in flight, because the controller refuses it with a `409` then — D232's rule for the
environment rows. Delete (`9_timer@1`) is on every row, reached by right-click. Neither command is on
the palette.

`TimerVerbs` re-reads the timer from the store on every press, because the element the host hands a
command is the row as it was rendered: a timer gone since says so, and a Run Now pressed on a row
drawn before its run began says the timer is already running, each calling nothing. Delete confirms
in a modal naming the timer by title and repository — "It runs no more, and it can't be restored."
A delete answered `404` is silence, the timer being gone either way; any other refusal is reported
in the controller's words. Neither verb touches the rows: the timer's own frame moves them, as it does
in every other window.

`lib/controller.ts`'s `runTimer` and `deleteTimer` percent-encode the timer id into the path, since
it is opaque rather than drawn from a safe alphabet, unlike an env-id or a session name.

A skip or a failure is not announced here (D231), nor is a one-off's entry into the error state: its
row's icon and hover show it, and the bot is where it is announced
([D271](../../bot/docs/runtime/timers.md)). Nor is the forced stop of an environment on a timer
overflow slot: nothing on the row shows it, and the bot alone announces it.
