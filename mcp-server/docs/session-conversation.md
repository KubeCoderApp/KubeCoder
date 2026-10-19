# The conversation beside the handle (D259)

A headless session has two identities: the ① `name` the tools pass around, and the Claude
conversation behind it. The handle is the name and only ever the name
([session-tools.md](session-tools.md#the-handle-is-the-name-never-a-uuid)); this doc is the second
one — the field that reports it, the argument that picks it back up, and the assertion that catches
a handle pointing somewhere else.

## Reading it: `conversation_id`

`SessionInfo` carries the conversation as `conversation_id`, **beside** `session_id` and never in
place of it. `list_sessions` reads it off `SessionView.session_id` and `get_session` off
`StatusSnapshot.session_id` — one meaning on both paths, so the list and the status can never
disagree ([the wire field](../../docs/api/worker-api.md#status-snapshot-shape-both-kinds)). It is
`None` for an interactive session, and for a headless one bound to no conversation yet.

`get_session_response` carries the same field on every reply, `running` included, so a driver that
only sends and polls holds the id without an extra call — and still holds it when a pod restart
empties the registry before its next poll. The tool reads the status a second time once the stream
ends rather than reusing the guard's snapshot, which predates the turn's output: a fresh session's
first turn mints its id only as that output arrives, and a `/clear` re-mints it the same way. When
that second read fails, the guard snapshot's id stands, because the reply carries the turn's text
and a failed lookup must not cost the caller that.

All three readers carry it on **every** call rather than at create only, which is what makes it
usable: a `/clear` inside the session mints a new conversation, so a caller's stored id goes stale
in place and re-reading is the only way to notice.

## Carrying it on: `resume`

`start_headless_session` takes the id back as `resume`. That is the pair's point — the transcripts
`--resume` reads live under `~/.claude` on the **shared home**, not in the pod, so a conversation
outlives the pod that ran it while the headless registry does not (D149). A create that passes
`resume` is bound from the moment of create: its snapshot, and the list, report the id before any
turn runs.

Neither start verb returns the conversation id: `start_session` returns the handle alone, and
`start_headless_session` the handle with the agent and model it launched with. A caller that passed
`resume` already holds the conversation id, and one that did not has none to be told yet — its
first turn's `get_session_response` reply carries it.

## Asserting it: `expect_conversation_id`

Every handle-taking tool — `get_session`, `end_session`, `send_session_message`,
`get_session_response`, `get_session_log`, `interrupt_session` — takes an optional
`expect_conversation_id`, the conversation the caller believes the handle names.
`_assert_conversation` compares it against a status snapshot of whatever session holds that name
**now** and raises before the tool does anything else, so a refused call has changed nothing. A
session bound to no conversation at all fails the assertion rather than passing it: that is the
post-restart case the guard exists for, not a gap in it.

The hazard is ordinary rather than exotic. A pod restart empties the headless registry (D149) while
the names it hands out are the same `claude`, `claude-2` sequence, so an old handle either finds
nothing — a clean ① `404` — or finds whichever session was created next, and addresses a stranger
silently. The guard is what closes the second case, and it is **opt-in**: a call that passes none
takes the unguarded path verbatim, with no extra ① round-trip anywhere.

The refusal reads `adapter refused the request [conversation-mismatch]: …`, carrying its slug in
brackets the way the ① refusals carry theirs ([error-mapping.md](error-mapping.md)) so a calling
model can branch on it. It names both causes, because they take different fixes: a recycled name
(re-read `conversation_id`, or resume the conversation you meant), or a `/clear` that re-minted this
session's id (re-read it).

The check runs **before** `_require_headless`'s kind test, so an interactive session under a handle
the caller expected to be its own headless conversation reads as the stale handle it is rather than
as a wrong-kind mistake.

Guarding `end_session` costs it its idempotency. Unguarded it makes the one ① `DELETE`, which is a
`204` no-op for a name that is already gone; guarded it has to read the session first, and that read
`404`s. The tool's docstring says so, because the caller is a model choosing between the two shapes.

## What this is not

It re-keys nothing. The handle stays the worker-owned name at every site, and no second identity
value is minted anywhere — the assertion is over a value the worker already holds, which is also why
a `/clear` that moved the conversation is *supposed* to trip it.
