# Timers — scheduled prompts

A **timer** is a prompt KubeCoder runs on a schedule, unattended, in one of a project's
environments. When a timer comes due, KubeCoder picks an environment of that project that nothing
is using, runs the prompt there as a headless Claude session, and records how it went. When it had to
start the environment for the run, it stops it again afterwards. A run never waits for an environment
to come free: a run that finds none is skipped.

A timer belongs to a **project**, not to an environment. The project is the repository, in
`owner/Name` form, and the timer covers every environment created from that repository. The
repository is matched without regard to case, so `acme/Widgets` and `acme/widgets` are the same
project. A project needs no environment for a timer to be created.

## What a timer is

- **A title**, required: it may not be blank, and like an environment's display name it is at most
  64 characters with no control characters.
- **A prompt**, required, up to 65,536 characters. It is the first message of a fresh conversation,
  so it has to stand on its own: the run remembers nothing from the timer's earlier runs.
- **A schedule**: exactly one of `at`, a single moment, or `cron`, a repeating one (below).
- **A model and a reasoning effort**, both optional. Left unset, the run gets the same defaults any
  headless session gets.

## Where you manage timers

Four places reach timers, and only the first two create one: the bot and the desktop extension
show, run and delete them.

- **[`kc timer`](../reference/cli/kc-timer.md)**, inside an environment: create, list and delete
  the timers of that environment's own project, and no other.
- **[The automation adapter](../using/automation.md#timers)**: list, read, create, delete and run
  the timers of **any** project, and read a run's log. An environment granted
  [`fleetAdmin`](../reference/config-yaml.md#capabilitiesfleetadmin) has these tools too, so its
  agent can schedule a prompt for another project.
- **[Telegram](../using/telegram.md#timers)**: **Timers** on the Home screen lists every project's
  timers, and a timer's own screen shows its records and offers **Run now** and **Delete**.
- **[The desktop extension](../using/vscode-desktop.md#timers)**: a **Timers** section lists every
  project's timers, with **Run Now** and **Delete** on each.

No `kc timer` verb names a repository, and another project's timer is not found by it.
`kc timer create` takes `--title`, the prompt from a file with `--prompt-file` (`-` reads it from
standard input), exactly one of `--at` and `--cron`, and optionally `--model` and
`--reasoning-effort`; it prints the new timer's id, schedule and next run. `kc timer list` shows
each timer's id, schedule, next run, last success, last failure with its outcome and reason, and
title, with every time to the minute in the deployment's timezone and its UTC offset;
`--output=json` prints every timer whole, prompt included. `kc timer delete <id>` deletes the timer
`list` shows under that id. Each exits `0` when done, `2` on a usage error such as passing both
`--at` and `--cron`, `3` when KubeCoder refused the request, printing what it answered, `4` when
this environment is not allowed to make it, `5` when KubeCoder cannot be reached, and `1` for
anything else, a timer id that does not exist included.

**Run now** starts one extra run straight away, taking an environment and running the prompt
exactly as a scheduled run does. It leaves the schedule where it was: a one-off still runs at its
`at`. It is refused while the timer has a run in flight. Its outcome is recorded like any other
run's.

## When it runs

### A one-off: `at`

`at` is a date and time with its UTC offset, in RFC 3339 form:

```
2026-09-20T09:00:00+02:00
```

The offset makes it one exact moment, so no timezone setting changes when it runs. An `at` that is
already past runs at the next check.

### A repeating timer: `cron`

`cron` is a five-field cron expression: minute, hour, day of month, month, day of week.

```
0 9 * * 1-5
```

That one runs at 09:00 on weekdays. There is no seconds field, no `@daily`-style alias and no `H` or
`R` field, and an expression that can never fire (`0 0 30 2 *`) is refused.

The expression is read in the deployment's timezone, the
[`timezone`](../reference/controller-yaml.md#timezone) in its `controller.yaml`, which is also the
zone every environment's clock runs in. There is no per-timer zone. A zone KubeCoder cannot resolve
reads every timer's `cron` in UTC instead.

### When the clock changes

On the nights the clock goes forward or back, a timer runs the way the classic Unix cron (Vixie
cron) runs its jobs. Which way depends on its minute and hour fields:

- **A fixed-time timer**, one where neither the minute nor the hour field starts with `*`, runs once
  whatever the clock does. A range or list such as `1-3` or `0,30` still counts as fixed. A time the
  clock skips runs at the first minute after the jump, and skipped times that land on that minute
  share one run. A time the clock passes twice runs the first time only. In the default
  `Europe/Amsterdam`, `30 2 * * *` runs at 03:00 on the last Sunday of March. On the last Sunday of
  October it runs once, at the first 02:30.
- **A timer whose minute or hour field starts with `*`** (`*`, `*/15`) follows the clock. It runs in
  both passes of an hour the clock repeats and not at all in an hour it skips, so `*/10 2 * * *`
  does not run on the March night.

A timer whose every time falls in an hour the clock skips never runs. `* 2 * 3 L0`, every minute
from 02:00 to 02:59 on the last Sunday of March, is one in `Europe/Amsterdam`. Such a timer is
accepted when you create it, and shows no next run.

### Why 09:00 ran at 09:02

KubeCoder checks every timer once a minute, so a run starts up to a minute after its time. Beyond
that:

- **An occurrence missed while KubeCoder was down comes due late, once**, at KubeCoder's first
  check. Only the most recent missed occurrence does: a daily 03:00 timer comes due once when
  KubeCoder is back after a weekend down, and an hourly one once, for the latest hour, after five
  hours down.
- **A stopped environment has to be started first.** The prompt is sent only once the environment
  is up and its setup has finished.

Every run records the occurrence it ran for beside the moment it started and the moment it ended,
so the record shows how late it was.

A timer's **next run** is the next occurrence after the last one used up. For a one-off, that is its
`at` until it has run, and then there is none.

## Which environment a run takes

The run looks at every environment of the project, in natural, case-insensitive order of their
visible names: the display name, or the environment id where there is none. `dev 2` comes before
`dev 10`, and `Alpha` before `beta`. It takes the **first available** one, which is an environment
that meets all of these:

- it is `running`, in normal mode rather than [recovery mode](recovery-mode.md);
- no start or stop of it is in progress, and its setup has finished;
- no other run holds it, whether a timer's or a
  [prompt run](../using/automation.md#prompt-runs)'s;
- none of its sessions is **working**. The run asks the environment itself at the moment it picks,
  and an environment that does not answer is not available.

A session is working when:

- **an interactive session** has Claude in the middle of a turn, or Claude finished its turn with a
  background command it is still tracking;
- **a headless session** has a turn in flight.

Nothing else counts. An idle session does not, and neither does one waiting on your answer to a
question or a permission prompt. **An attached terminal counts for nothing**, so a timer can run in
an environment you have open, beside a session that is waiting on you. When the environment cannot
tell whether an interactive session is working, that session counts as not working.

Two runs never share an environment. Timers of one project that come due in the same minute take
different environments, start one, or are skipped.

### Starting a stopped one

When no environment is available, the run starts one. It takes the first environment, in the same
order, that is `stopped`, in normal mode, has no [error](lifecycle.md#errors-and-warnings) recorded
against it, and is not being started by another run. It is an ordinary
[Start](lifecycle.md#start), so a full environment cap refuses it and the run is skipped for lack of
capacity.

The run then waits up to 15 minutes for the environment to come up and finish its setup, and checks
it again as above. If something started working in it meanwhile, the run is skipped. When there is
nothing stopped to start, because every environment is errored, in recovery mode or in the middle of
a start or stop, the run is skipped as in use.

### Stopping it again afterwards

An environment a run started is stopped when the run is done with it, whatever the outcome, and also
when the timer was deleted during the run. The stop is **guarded**. The environment is left running
if another run holds it, or if a session other than the run's own is working in it, with
*working* as defined above. It is also left alone when it cannot be reached, and when it is already
stopped, errored or being deleted. An environment still coming up is given up to 15 more minutes,
and one still coming up after that is stopped anyway.

An attached terminal does not keep it up. If you opened a session in a timer-started environment and
it is sitting at the prompt when the run ends, the environment is stopped under you. Your interactive
sessions come back on its next [Start](lifecycle.md#start).

An environment the run did not start is never stopped by it.

## The run itself

- **A fresh headless session** ([the two kinds](sessions.md#the-two-kinds)) is created in the
  environment's configured [`cwd`](../reference/config-yaml.md#cwd), with the timer's model and
  reasoning effort, and the prompt is sent to it. While the run lasts it is in the environment's
  session list like any other headless session.
- **It works in the environment's own checkout.** That is the same working tree your own sessions
  use, uncommitted changes included, and whatever the prompt tells Claude to do there is what happens.
- **It has the tools every session has**, the
  [`notification`](../using/automation.md#notification-reaching-you) tool among them. A run that
  succeeds tells you nothing by itself. To hear from it, ask for a notification in the prompt.
- **One run timeout covers every timer.** It is `timers.runTimeoutMinutes` in the deployment's
  [`controller.yaml`](../reference/controller-yaml.md#timers), 60 minutes when unset, and there is no
  per-timer timeout. It counts from the moment the prompt is sent, so starting the environment does
  not count against it. A turn still going when it runs out is interrupted, and the run fails.
- **The session is ended when the run is done**, in every outcome. Just before, KubeCoder reads
  its conversation id and its whole log, and the timer keeps both with the reply (below). The
  session's own log goes with the session.

## What a timer records

- **Next run**, as above.
- **Running**, while a run is in flight: the occurrence it runs for, when it started, the
  environment once one is picked, the session once it exists, and whether the run started the
  environment.
- **Last success**: the most recent run that completed, with the occurrence it ran for, when it
  started and ended, its environment and session name, Claude's final reply, and the conversation
  id. A reply longer than 4,096 bytes keeps only its end, behind a `…`, 4,096 bytes in all.
- **Last failure**: the most recent run that was skipped or failed, with the same facts plus its
  outcome and reason. A skip also lists each environment the run looked at and why it could not use
  it: which session was working, that its setup was still running, that it was not running, and so
  on. A failed start names the environment it started and what went wrong with it.
- **The log of each**: the whole condensed activity log of the run behind the last success, and of
  the one behind the last failure, the same lines a headless session's log shows while it lasts.
  Read it with [`get_timer_log`](../using/automation.md#timers). A skip, a start that failed, a run
  lost to a restart and a log that could not be read keep none, never an earlier run's.

Only the latest of each is kept, so a failure's log is still there after later successes. There is
no longer history.

| Outcome and reason | What happened |
| --- | --- |
| skipped, `no-environment` | the project has no environment |
| skipped, `in-use` | no environment was available and none could be started, or the one the run started was taken while it came up |
| skipped, `no-capacity` | no environment was available, and the environment cap refused starting a stopped one |
| failed, `start` | the start was refused for another reason, or the environment came up errored, came up stopped, or was not up with its setup finished within 15 minutes |
| failed, `worker-unreachable` | the environment stopped answering during the run, or was stopped under it |
| failed, `timeout` | the turn outran the run timeout and was interrupted |
| failed, `turn-error` | the turn ended in an error or someone else interrupted it, with its text kept as the reply, or the environment refused one of the run's session requests |
| failed, `controller-restarted` | KubeCoder restarted while the run was in flight |
| failed, `controller-error` | KubeCoder hit an error it does not handle during the run; what it was is in KubeCoder's log |

A `controller-error` run names its environment and session only as far as it got, and is cleaned up
like any other: its session is ended, and an environment it started gets the guarded stop.

The **conversation id** is the conversation the run's session was bound to. Start a headless session
in the record's environment with it as `resume`, and that conversation carries on where the run left
it. It is empty when the run's turn never began, when KubeCoder restarted during the run, and when it
could not be read.

**A skip or a failure is never retried or queued.** The occurrence is used up, and the timer's next
run is its next occurrence. A project with no environment has every run skipped until it has one,
and the timer stays.

## How you hear about a skip or a failure

When a run is skipped or fails, the [Telegram bot](../using/telegram.md) posts a message to every
chat it serves, with a notification sound. It names the timer and its repository, says skipped or
failed and why, and names the environment the run reached where it reached one. Below that comes
one line for each environment the run looked at and could not use, with the reason: the first five,
then *… and N more*.

```
⏭ Timer skipped: Nightly triage · acme/Widgets — every environment was in use:
• dev 1: session claude-2 is working
• dev 2: its setup is still running
```

```
❌ Timer failed: Nightly triage · acme/Widgets — timed out in dev 1
```

An environment is named by its display name, or by its id where it has none.

Nothing is sent:

- **for a run that succeeded.** To hear from one, ask for a notification in the prompt.
- **for a run that ended while the bot was restarting or could not reach KubeCoder.** When it is
  back it reads every timer again and announces none of what it finds. The timer's record still
  shows the run, on the bot's Timers screen and everywhere else.
- **for an occurrence that passed because a run was still going.** Nothing is recorded for it.

The desktop extension announces nothing: its Timers row turns to a warning or an error icon
instead.

## A run still going when the next one is due

The next occurrence is not scheduled. It is used up, so the next run moves on, and nothing is
recorded as a success or a failure for it. Take a `*/5` timer whose 09:00 run takes twelve minutes:
09:05 and 09:10 pass without a run, and 09:15 runs. The **running** record is what shows the run in
flight.

## Deleting a timer

Deleting a timer stops its later runs and deletes its logs, and does nothing to a run in flight.
That run finishes, ends its session and stops an environment it started, under the same guard. Its
outcome and log are dropped, because the timer is gone.

## When KubeCoder restarts

Timers and their records survive a restart of KubeCoder and every new version of it.

A run in flight does not survive one. It is not resumed and not run again. A new KubeCoder version
also restarts every running environment, which takes the run's session with it. When KubeCoder is
back, it records that run as failed with `controller-restarted`, with no log and no conversation
id. It then ends the run's session if the session survived, and gives an environment the run had
started the same guarded stop. A [prompt run](../using/automation.md#prompt-runs) in flight is
cleaned up the same way. No run of either kind starts before then.

## A one-off is kept for a week

Once its occurrence has run or been skipped, a one-off stays, outcome and all, until seven days after
its last run ended. KubeCoder then deletes it, its logs with it. A repeating timer is never deleted
this way, nor is a one-off whose `at` is still ahead or one whose run is in flight.
