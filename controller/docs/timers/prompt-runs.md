# Prompt runs: a timer's run on demand, and its webhook

A **prompt run** is one prompt `POST /prompt-runs` asks the controller to run once, at once, with no
timer around it. `StandaloneRunService` (`standalone_runs.py`) owns it. The run itself goes through
the same `PromptRunner` a timer's run does ([runs.md](runs.md)): the pick, the claims, the start,
the turn, the session end and the stop. Its `RunRequest` names no scheduled timer, so it never
starts an environment on an overflow slot and never waits for a slot: a start refused admission is
`skipped / no-capacity` at once. This doc covers what wraps it: the in-flight file,
the boot pass over runs a restart lost, and the webhook the outcome is delivered to. The route, the
payload and the delivery schedule as a caller sees them are the contract's
([Prompt runs](../../../docs/api/controller-api.md#prompt-runs--a-timers-run-on-demand)).

## Accepting a run

`start` applies the rules a timer's prompt gets, the same functions rather than copies:
`environment_service.require_repo_format` for `repo`, `timers.require_prompt` for `prompt`, and
`timers.default_when_empty` for `model` and `reasoningEffort`. A `webhookUrl` must parse as an
`httpx.URL` with an `http` or `https` scheme and a host (`_require_webhook_url`). A project with no
environment, or only managed ones, is accepted, and its run ends `skipped / no-environment`.

The run id is `secrets.token_hex(8)`: random, never a per-process counter. A webhook receiver
outlives controller restarts, so an id must not come round again. `start` writes the run's
in-flight file, spawns `_run` as a task, and answers the id; the route is `async def` so that task
lives on the event loop the timers' runs share. The route is operator-only, like `/timers`. An
environment's self-action token cannot start a run.

## The in-flight file

`StandaloneRunStore` (`standalone_run_store.py`) keeps one file per run in flight:

```
<zfs>/system/prompt-runs/<runId>.json
# {"runId", "repo", "askedAt", "envId", "sessionName", "startedEnvironment"}
```

It is written at acceptance and rewritten from each of the runner's reports, whole and
tmp-then-replace. It is removed once `run` has answered, which is after the stop of the environment
the run reached. A removal that raises is `logged`. The file is how far the run got:
the process's memory is lost to a restart, and the boot pass needs it. It carries no webhook URL.

## The standalone boot pass

`StandaloneRunService` captures the lost runs, every file on the share, at construction
(`in_flight`, in the order the runs were asked for). A file that does not read as a record is logged
as an error and left where it is, and nothing cleans up after its run. `recover` is the second pass
`PromptRunner.recover` runs, after the timers'
([schedule.md](schedule.md#the-boot-pass)). For each lost run it:

1. removes the file;
2. ends the run's session if one was recorded (`PromptRunner.end_lost_session`);
3. claims the environment if the run had started it, through `PromptRunner.lost_run_stop`, and
   spawns the guarded stop that call answers as a task of its own.

Each of the first two steps is `logged`, and that run's later steps and every other lost run still
run. There is no record to write and nothing is delivered: the webhook URL lived in the lost
process only.

## The end, delivered

Once `run` has answered and the file is removed, a run asked for with a webhook URL has its outcome
handed to `WebhookSender.deliver`. `_outcome` builds the contracts `PromptRunOutcome`, `{runId,
repo, success, failure, log}`. The record is `prompt_run.outcome_record`, the builder a timer's
record comes from, with `askedAt` as both `scheduledFor` and `startedAt`. Exactly one of `success`
and `failure` is set, which the model validates, and `log` is the end's condensed log whole. A run
asked for without a URL delivers nothing, and no route reads a run back: the controller's log is
all that remains of it.

## D282 — the outcome reaches its caller by webhook, best effort

The operator ruled that a prompt run's outcome goes to a webhook, best effort. The controller
retries with an exponential backoff from 1 s for an hour, and a controller restart loses the
delivery. So `webhooks.py` holds a delivery as an `asyncio` task in memory, with nothing on the
share. The constants are fixed, not chart configuration:

- **`FIRST_DELAY` 1 s, doubling to `MAX_DELAY` 300 s, across `DELIVERY_SPAN` 3600 s.** Before each
  wait the sender checks `now + delay - first` against the span, and a delivery that would pass it
  is dropped with a Warning naming the run's label and the last failure. Attempt time counts toward
  the hour. Instant failures therefore make 20 attempts: at 0, 1, 3 … 511 s, then every 300 s up to
  3511 s.
- **An attempt is one `POST`** of the camelCase body, `Content-Type: application/json`, bounded by
  `ATTEMPT_TIMEOUT` (10 s). A `2xx` ends the delivery. Any other answer, or an `httpx.HTTPError`, is
  a failure. The client follows no redirects, httpx's default, so a `3xx` is a failure too.
- **No signature, secret or authorization header** goes with it. Log lines name the delivery by
  the run's label, not by its URL.
- **Shutdown drops what is pending.** `StandaloneRunService.stop` cancels its runs and the boot
  pass's guarded stops, then `WebhookSender.stop` cancels every delivery. A cancelled run ends no
  session and delivers nothing, and its file stays for the next process's boot pass
  ([startup-and-daemons.md](../architecture/startup-and-daemons.md#shutdown)).

A delivery holds no claim and no environment, and the run has fully ended before one starts, so a
slow receiver delays no run.
