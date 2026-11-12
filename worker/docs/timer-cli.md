# `kc timer` — this project's timers

`kc timer create`, `list` and `delete` (`internal/timercli`) manage the timers of the pod's own
environment's project: prompts the controller runs on a schedule
([the timer resource](../../docs/api/controller-api.md)). They are thin surface-① clients over the
env-scoped routes, `/environments/{envId}/timers`, bearing the per-env self-action token
(`controllerclient.TimerClient`). The controller owns every rule of a timer and resolves the project
from the environment's record, so no verb names a repository.

## D270 — in-pod timer management is `kc timer`, for the pod's own project

The operator first asked for MCP tools inside an environment to create, list and delete its
project's timers, and ruled CLI verbs instead: the in-pod MCP server keeps its two tools and gains
none. The daemon originates no controller call (D002), so an in-pod tool would have cost either
that invariant or a second in-pod MCP server, while an agent already runs `kc env stop` through its
shell. The verbs also get a generated reference page each, survive in a headless session launched
with `--strict-mcp-config`, which loses the loopback server, and leave a `fleetAdmin` environment no
clash between an in-pod `create_timer` and the adapter's. The verbs reach **this** project only.
The routes they call resolve the project from the caller's own environment, and the self-action
guard admits the `timers` action on those routes alone
([auth.md](../../controller/docs/architecture/auth.md)), so a pod cannot reach another project's
timers and a timer id of another project answers `404`. Every project's timers, and running one now,
are the operator's surfaces': the bot, the desktop extension and the MCP adapter's timer family.
A `fleetAdmin` environment holds that adapter too, and its preamble says which to use when
([setup/claude-md-template.md](setup/claude-md-template.md)).

## The verbs

- **`create`** takes `--title` and `--prompt-file` (required), exactly one of `--at` and `--cron`,
  and optionally `--model` and `--reasoning-effort`; cobra enforces all of that before `RunE`, and a
  positional is a usage error. The prompt is read whole from the file, or stdin under `-`, and sent
  as read, a trailing newline included. Every value passes verbatim and an empty optional stays off
  the wire, so the controller's `422` is the one validation. An unreadable prompt exits 1 before
  anything is dialed. The answer prints as `timer <id> created: <title>`, then `schedule:` and
  `next run:` lines.
- **`list`** prints `ID`, `Schedule`, `Next`, `Last success`, `Last failure` and `Title`. The id
  leads because `delete` takes it; the title trails as the unmeasured free-text column
  ([cli-output.md](cli-output.md)). The last failure reads `<time> <outcome> (<reason>)`, an absent
  instant reads `-`, and an empty project prints `no timers`. Next reads a one-off's retries in the
  bot's and the desktop's words (`next`): `retry <n> at <time>` while a retry is pending, `n` its
  `failedRuns` and the time its `retryAt`, and `in error` once its retries are used up. A retry in
  flight reads `-`, as any timer with no next run does. The `Timer` subset decodes `failedRuns` as a
  plain `int`, a wire `null` reading `0`, which `next` reads only beside a set `retryAt`.
  `--output=json` is a bare, indented array of the controller's documents **verbatim**
  (`Timer.Raw`), prompt included, and `[]` when empty ([cli-output-flag.md](cli-output-flag.md)).
- **`delete <timer-id>`** takes exactly one positional and path-escapes it, so it can only ever name
  one path segment.

`kc timer` itself is a runnable category parent, as `env` and `project` are
([cli-tree.md](cli-tree.md)). The exit codes are the lifecycle verbs' map, shared through
`lifecyclecli.Failure` ([cli-exit-codes.md](cli-exit-codes.md#per-command-codes)).

## Times read in the timer's own zone

Every instant renders to the minute in the timer's `timezone` — the zone its `cron` is read in —
with its numeric offset (`2006-01-02 15:04 -07:00`), so a `0 3 * * *` timer's runs read 03:00 and
the offset keeps each one unambiguous. The schedule reads `cron <expr>` or `at <time>`, the MCP
adapter's `list_timers` words.

The zone is an IANA name the controller resolved, and the dev image kc runs in is the operator's
configuration, which may carry no zone database (D217). So kc embeds one (`time/tzdata`) rather
than depend on the image. A name even that lacks renders in UTC, which the offset still states.
