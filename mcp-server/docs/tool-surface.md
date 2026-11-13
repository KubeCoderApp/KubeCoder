# Declaring a tool

Thirty-seven tools in five families, all registered onto one `FastMCP`. A family is a module under
`tools/` exporting `register_<family>_tools(mcp, context)`; `build_server` creates the server and
calls each in turn. Adding a family is one module and one line — no transport work.

| Family | Module | Tools |
| --- | --- | --- |
| Environment | `tools/environment.py` | list / get / create / delete / stop / kill / start / reset / rename / restart / cleanup-repo |
| Project | `tools/project.py` | `list_projects` + the `build` / `test` / `lint` / `setup` verbs |
| Session | `tools/session.py` | the lifecycle and headless-drive tools — see [session tools](session-tools.md) |
| File | `tools/file.py` | `list_files` / `read_file` / `find_files` / `write_file` / `delete_file` over the ① file routes: an env's `/work`, running or stopped, as text |
| Timer | `tools/timer.py` | list / get / create / delete / run / a run's log, over the operator's `/timers` routes, for every project, and `run_prompt` over `/prompt-runs` |

The full set is pinned by an **equality** assertion, not a subset check
(`tests/test_session_tools.py`'s `test_registers_the_full_tool_surface`), so adding or renaming a tool is a deliberate act that fails
the suite until the expectation moves with it.

## Nothing about a tool is declared twice

A tool is an `async def` decorated with `@mcp.tool()`. Its **signature** becomes the input schema and
its **return annotation** becomes the output schema, both derived by FastMCP from the pydantic types
— the `kubecoder_contracts` wire models, or the adapter's own reply models where
[D265](#replies-gets-carry-everything-lists-carry-headlines-operations-report-their-own-result-d265)
shapes the reply. There is no second copy of a name, an argument list or a schema anywhere in the
adapter, and none in the client either: the client reads them off the live `tools/list`.

This is the same principle the worker's in-pod tools follow, reached by a different mechanism. The
worker's Claude is served from a generated `tooldefs.json` artifact because a Go binary cannot
introspect pydantic at runtime; the adapter is itself Python, so it derives its schemas in-process
and consumes no artifact. See
[the contracts module map](../../packages/kubecoder-contracts/docs/module-map.md) for the artifact
side.

Two things carry the human-readable half:

- **The docstring is the tool description** the calling model reads — it is interface, not
  commentary. It should say what the tool does, what it returns, and what makes it fail.
- **`Annotated[T, Field(description=...)]` describes an argument.** Descriptions shared across tools
  are module-level aliases rather than repeated literals: `Env`, `Project`, and the session family's
  `SessionId` / `ExpectConversationId` / the `Start*` launch arguments, the env family's
  `Wait` / `OperationWait` / `WaitMs` / `IncludeSetupOutput` / `IncludeImageDrift`, the file
  family's `FilePath` / `Offset`, and the timer family's `TimerId`. `tools/project.py`, `tools/session.py` and
  `tools/file.py` import `Env` from `tools/environment.py`, so the env identifier is described once
  for every tool that takes it. The long-polls' `wait_ms` descriptions share a closing sentence,
  `waits.py`'s `WAIT_SIZING`: size the wait as though the call holds the caller's turn, because a
  sub-agent's call is never moved to the background, nor is a headless session's without
  `CLAUDE_AUTO_BACKGROUND_TASKS`.

The file family copies the gitblit MCP server's file tools rather than inventing a vocabulary: the
tool names, the arguments — their names snake_case like every other tool's (`start_line`,
`end_line`, `path_pattern`, and its own `expected_sha256` and `tail_lines`) — the defaults, the
limits a larger `limit` is clamped to, and `read_file`'s numbered lines and 128 KB cap. Where
gitblit refuses any read over that cap, `read_file` refuses only a whole read: a range or a tail
reads a file up to ①'s 16 MiB and is cut at 2,000 lines (`READ_FILE_MAX_LINES`) or 128 KB of
returned content, the line-number prefixes counted, whichever comes first. A read with no range
stays all-or-nothing because `write_file` replaces the whole file, so a read → edit → write never
drops a tail it was never shown. It names an `env` where gitblit names a repo and takes no
`revision`: the files are the env's working tree.

The server itself also carries `instructions` (`server.py`'s `SERVER_INSTRUCTIONS`) — the orientation the client sees
before any tool: what the server is for, that every environment, session and project tool names its
environment explicitly, and that `create_environment`, the timer tools and `run_prompt` name a repo
instead.

## Every tool names its target explicitly (D153)

There is no server-side "current environment" and no way to set one. Every tool that acts on an
environment takes an explicit `env` argument. Three take none:

- **`list_environments`**, which targets no single environment.
- **`create_environment`**, whose environment does not exist yet: it names the `repo` to create one
  for.
- **The timer family** — `list_timers`, `get_timer`, `get_timer_log`, `create_timer`,
  `delete_timer`, `run_timer`, `run_prompt`. A timer and a prompt run belong to a project, named by
  its `repo`, and not to an environment: each run picks one of that project's environments when it
  starts. `create_timer` and `run_prompt` name the `repo`, `list_timers` optionally filters on one,
  and the rest name the timer by its id. The operator's reason: "timers
  are associated with repos because I want to have flexibility in where they're executed. That's
  by design."

The reason for the rule is the client. An autonomous agent fans out across several environments
concurrently over one stateless connection — with an implicit current env, two interleaved calls
would race for it, and a stateless transport could not hold it anyway. An explicit target also makes
every tool call self-contained in the transcript, so a call can be read, retried or replayed on its
own.

## Replies: gets carry everything, lists carry headlines, operations report their own result (D265)

The rule, in the operator's words:

> - get's get everything (optionally some extended content behind flags).
> - list's get the headlines. name, status, and maybe a few more items that are high value. Enough
>   not to get too many 1+N scenarios.
> - the rest get terse responses, unless the tool obviously wants to return more data (read file,
>   bash tool call, etc).
>
> Rationale: the model knows it can call a get for state, so a terse ok/failed reply is usually the
> better one.

An operation with nothing to report answers a plain OK. One that produced a result reports *that
result*, never the get or the list row: returning the `get` result is "a lazy escape hatch" — the
caller asked for an operation and wants to know how it went. Every tool's description states its
reply shape, because the description is all a caller reads before it calls.

- **Gets.** `get_environment` returns ①'s `Environment` whole, with two extensions behind flags.
  Every setup step's `outputTail` comes back **blanked** unless `include_setup_output` is set. The
  blanking is a `model_copy` of ①'s model. Step names and statuses stay, since they are the
  failed-step signal; only the captured output goes, at up to 4 KB per step. Blanking rather than
  dropping is forced by the field being a non-optional `str`, which is why the description says a
  blank tail means *suppressed*. The reply is `EnvironmentDetail`, ①'s `Environment` plus one
  member, `imageDrift`: ①'s `GET /environments/{envId}/image-drift` answer verbatim when
  `include_image_drift` is set, read on the default client after any wait, and `null` otherwise.
  It is opt-in because ① asks the registry on every such call, under the bring-up's 5 s budget. It
  lets a driver check that a restart picked up the image a tag points at now (KC-225).
  `get_session` returns the whole status snapshot, bridged ([session tools](session-tools.md)). `get_timer` returns ①'s `Timer` whole.
  `get_timer_log` returns `{record, started_at, ended_at, text}`: which record's run, that record's
  two times, and the run's whole condensed log, its lines joined by newlines as `get_session_log`
  joins them, null when the run left none. `record` defaults to the later of the two records.
  `read_file` is the rule's own "read file": `{content, sha256, totalCount, limitHit, lineCut}`,
  camelCase as the lists' replies are — the numbered lines asked for, the whole file's hash, which
  guards a later `write_file`, the file's line count, whether a range or a tail was cut at a cap,
  and whether its one line was, being over 128 KB on its own (its start kept for a range, its end
  for a tail).
- **Lists.** `list_environments` returns `{items, unprojectable}`. An item is a headline: env id,
  name, the client that manages the environment (`managed_by`, null for none), repo, status,
  status reason, setup's overall state with the names of the steps that failed, each open issue's
  severity and title, and when the environment was last used (`last_env_activity`,
  [D287](../../docs/architecture/env-activity.md)). Two of those earn their place by sparing a get
  per environment: a sweep for idle environments filters the fleet on `last_env_activity` in one
  call, and a driver tells another client's environments from its own and leaves them alone off
  `managed_by` ([D296](../../controller/docs/lifecycle/operations.md#the-managing-client-d296)) —
  the list's `managed_by` filter narrows to one client's. Everything else is `get_environment`'s.
  `unprojectable` stays beside the items: the ids whose record the controller holds but could not
  read on that call (D248). `list_sessions` returns the session row. `list_projects` returns
  `{project, description, cwd}` rows and adds `ProjectView.repo` back **only** to rows whose
  `project` name collides across the env's repos — a `root` per cloned repo, typically — so the
  disambiguator appears exactly where it disambiguates (`tools/project.py`'s `_project_rows`).
  `list_timers` returns bare `TimerRow`s in ①'s creation order:
  `{timer_id, title, repo, schedule, next_run_at, last_run_at, last_outcome, failed_runs, retry_at,
  in_error}`. `schedule` is `cron <expr>` or `at <time>`; `last_run_at` and `last_outcome`
  (`succeeded`, `skipped`, `failed`) come from whichever of `lastSuccess` and `lastFailure` started
  later — a timer's runs never overlap — and are null on a timer never run. `failed_runs`,
  `retry_at` and `in_error` are ①'s `failedRuns`, `retryAt` and `inError` in the row's snake case:
  a one-off's retries. The prompt and why a run ended are `get_timer`'s.
  `list_files` and `find_files` return ①'s `FileListing` and `FileFindResult` whole: an entry is a
  path, already its own headline.
- **Operations.**
  - `create`, `start`, `reset` and `restart_environment` report
    `{env_id, name, wait_ended, status, status_reason, failed_setup_steps, error_issues}`.
    `wait_ended` is ①'s `KubeCoder-Wait` answer mapped, never the adapter's own judgement: no wait
    asked is `no-wait`, `not-answered` is `expired`, `answered` on an env reading `error`, `stopped`
    or `deleting` is `failed`, and any other `answered` is `reached-ready` or `reached-settled` —
    the level the call asked for, which ① does not echo. The failure detail — each failed setup
    step's name and output, the error issues' titles — rides whenever the env carries one, not only
    on `failed`: setup is advisory, so a failed step arrives on a `reached-settled` result.
  - `delete`, `stop` and `kill_environment` return `{}`, a delete of an env already gone included.
  - `rename_environment` returns `{old_name, new_name}`. The old name is read before the rename,
    as the session tools read before they act.
  - `cleanup_repo` returns `{removed_copies}`. A partial refusal is a tool error, as every ①
    refusal is, and its message names the copies removed and those left in place (the `409`'s
    extensions).
  - `start_headless_session` returns the handle with the agent and model the session launched
    with; `start_session` the handle alone.
  - `create_timer` returns `{timer_id, next_run_at}`; `delete_timer` and `run_timer` return `{}`.
    A timer run's outcome is read back with `get_timer` and its log with `get_timer_log`, as the
    adapter polls only.
  - `write_file` returns `{sha256}`, the hash of the bytes written, so a next guarded write needs
    no read; `delete_file` returns `{}`.
  - `run_prompt` returns `{run_id}`. Its outcome never comes back through the adapter: the
    controller delivers it to the call's `webhook_url`, and no tool reads a prompt run back, so the
    description says what the webhook receives and that a run without a URL reports to nobody.
  - The project verbs return `ProjectCommandResult` unshaped — a command's output is what the
    caller asked for.
  - A tool whose operation has nothing to report returns `{}` rather than null, so the client
    always gets an object.

A reply is the adapter's own small model unless a contracts model *is* the shape. A model
annotation is also what makes the structured result an object of its own: FastMCP wraps a bare
`list` return under a `result` key, so an envelope such as `{items, unprojectable}` keeps its field
names *and* its second class.
