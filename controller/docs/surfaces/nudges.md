# The headless-response nudge (D277)

`NudgeService` (`nudges.py`, `context.nudges`) tells an interactive session, in its own Claude
session, when a headless session it drives has a response. It is the controller's one
cross-environment action: it reads one environment's worker and writes to another's. Who is nudged,
what the caller is told and why it is built this way are
[fleet-admin.md](../../../docs/platform/fleet-admin.md#an-interactive-driver-is-nudged-instead-of-polling-d277);
the ① wire is
[controller-api.md](../../../docs/api/controller-api.md#the-nudged-caller--send-and-response-d277).

## The note

A note — "tell session S in environment A when headless session T in environment B has a
response" — is a `PendingNudge` `{id, session, headlessEnvId, headlessSession}` held in A's own
record, `metadata.json`'s `nudges` ([metadata-record.md](../state/metadata-record.md)). It lives
there because its lifetime is A's. `take(A, S, B, T)` stores one unless a note for the same S, B and
T is already stored (`MetadataStore.add_nudge`, under the record's lock), so asking again takes no
second note and one result yields one nudge; it raises `KeyError` when A has no record. `id` tells
two notes for the same watch apart, so removing a delivered note never removes one taken after it.

The two headless routes take a note only for a caller `caller()` accepts: both identity headers
non-empty, naming an A that has a record. Anyone else gets the routes' ordinary answers.

- **The send** takes it once the worker has accepted the turn. The accepted send is what discards
  the previous turn's retained result, and a note taken before it would fire on that result.
- **The response read**, `response()`, reads T's response with `waitMs=0`. It answers the worker's
  frames through `event: result` when there is one; otherwise — the turn still running, or T's
  worker unreachable — it takes the note and answers `None`. Any other refusal is raised.

## The watch, the text and the delivery

Every stored note is followed by one `asyncio` task on the lifespan loop, armed when the note is
taken:

1. **The watch** reads T's response the way `get_session_response` does:
   `SessionService.response(B, T, None, offset)`, unbounded, parsed by `sessions.read_result`. A
   result the worker still retains therefore fires at once. The watch ends on the turn's `result`,
   or on any refusal but `worker-unreachable` — a `404`, B's `409` for not running, a `500`. An
   unreachable worker, and a stream that ends short of a result, are read again on the notification
   subscribers' `Backoff`, reopening at the last log offset. Ending a session closes its open
   streams short, and the next read answers `not-found`.
2. **The text** is `nudge_text`: `Headless session T on environment B has a response (turn N).
   Fetch it with get_session_response.` A watch that ended on a refusal has no turn, and the text
   leaves the parenthesis out.
3. **The delivery** is `WorkerClient.deliver_to_session`, the
   [inbox route](../../../docs/api/worker-api.md#deliver-a-message-into-an-interactive-session) on
   A's worker. A problem+json `not-found` (no session S) or `conflict` (S is headless) drops the
   note. Everything else is retried on the same backoff until it goes through: A not running, or
   without a pod IP or a readable control token; `503 session-unavailable` while S is not yet
   restored; A's worker unreachable; and a previous deployment's worker, which has no inbox route
   and answers Go's plain-text `404`.

Delivered or dropped, the note leaves A's record.

## Which stops drop A's notes

`drop(A)` cancels A's watches and clears its notes. The stop, kill and delete routes call it before
their op — before the delete because its teardown removes the record, and a note write racing that
removal would recreate A's folder. `kc env stop` and the MCP `stop_environment` reach the same stop
route. A timer's [guarded stop](../timers/runs.md#the-guarded-stop) calls it before it stops the
environment.

The stop inside a [restart](../lifecycle/restart.md) and the
[upgrade roll](../lifecycle/upgrade-roll.md)'s stop or kill call `EnvironmentService` directly and
keep A's notes: those environments are on their way back up, and the delivery waits for S. A stop of
B drops nothing either: the watch reads B's `409` and nudges.

## Across a controller restart

`start()` re-arms every stored note at boot, once the watch has warmed the live cache
([startup-and-daemons.md](../architecture/startup-and-daemons.md)). Before the warm every
environment reads not running, so each watch would end on that `409` and nudge with no turn.
`stop()` cancels and joins the watches at shutdown and leaves the notes stored. A controller-only
restart therefore loses no nudge, and after a promotion each re-armed note fires, because the
headless session it watches died with its pod.

`tests/test_nudges.py` holds the service; the drop and keep cases sit in `test_api.py`,
`test_upgrade_roll.py` and `test_timer_scheduler.py`.
