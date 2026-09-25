# The session tools

The session family is the one place the adapter does real translation. The controller's session
surface serves two kinds of session and several callers; the MCP client wants one uniform handle and
one uniform status. `tools/session.py` bridges the two, and the four bridges below are where the
family's bugs would live.

The family is **layered**:

- **Shared lifecycle**, valid for both kinds — `start_session` (interactive) and
  `start_headless_session`, `list_sessions`, `get_session`, `end_session`.
- **Headless-only drive** — `send_session_message`, `get_session_response`, `get_session_log`,
  `interrupt_session`.

The two start verbs are deliberately **two verbs, not one with an `interactive` flag**: they produce
sessions with different capabilities, so a boolean would hide the branch that actually matters. The
suite pins that split and both asymmetries by asserting the two schemas by equality —
`{env, project, cwd, initial_prompt}` interactive, `{env, project, cwd, resume, agent, model,
reasoning_effort, env_vars}` headless (`tests/test_session_tools.py`'s `test_two_distinct_start_verbs_no_interactive_boolean`).

## The handle is the name, never a UUID

The MCP `session_id` **is** the ① session `name` — the stable `claude`, `claude-2` key. It is never
a Claude conversation UUID. Every returned handle is a name and every incoming `session_id` goes
straight into the ① `{name}` path segment.

Both start verbs have to reach past the obvious field to honour this: `start_session` returns
`SessionOpResult.name` and **not** its `session_id` field (which holds the interactive UUID), and
`start_headless_session` returns the create snapshot's `name` and not its `session_id`, which is the
Claude conversation the session is bound to. A handle that was the UUID would be unusable on the very
next call — and the conversation is a separate, additional field the family carries in its own right
([session-conversation.md](session-conversation.md)).

## `status` means two different things, and never `None`

`mode` and `title` pass straight through. `mode` is `interactive` or `headless`; `title` is the
worker-derived display label — Claude's own resume-list title read from the session's transcript,
else the session's name — which ① types as required, so both tools carry it verbatim and neither
re-derives the fallback ([the worker's derivation](../../worker/docs/sessions/session-title.md)). It
is a label and not a handle: the `session_id` above is what the other tools take.

`status` is derived:

- **`list_sessions`** reports the **coarse** liveness `running` / `stopped`. The unified list does
  not carry the fine enum at all.
- **`get_session`** reports the **fine** `HeadlessStatus` — `starting | idle | busy | interrupting |
  ended | error` — for a headless session. For an interactive one the snapshot's `status` is `None`,
  because the fine enum is a headless concept, so the tool reports the coarse `running` — which says
  the session is **tracked**, not that it is live: the worker returns a snapshot for any tracked name
  and gates on no tmux liveness. The raw `None` is never emitted (`_snapshot_status`).

Beyond the list row, `get_session` carries the rest of the snapshot (D265) — `last_activity_at`,
`attached` (interactive only) and `turn`, `agent`, `model` (headless only), each null on the other
kind — while `list_sessions` keeps the row.

`project` is **omitted** from every session output. The ① shapes carry `cwd` but no launch-project
field, and recovering one from a cwd is lossy — a cwd may be a sub-path of a component, or shared by
several. Omitting it is honest; a fabricated null would not be.

## `project` or `cwd`, collapsed to one `cwd`

The ① start bodies name a launch directory with `cwd` alone, so the start verbs collapse their two
optional arguments (`_resolve_cwd`):

| Given | Sent to ① |
| --- | --- |
| neither | no `cwd` — the worker launches in the env's configured root |
| `cwd` only | verbatim; the worker resolves it ([the single rule](../../worker/docs/cwd-resolution.md)) |
| `project` only | resolved against `list_projects` — exactly one match ⇒ its `cwd` |
| both | refused: they both designate the launch directory |

A `project` matching nothing is refused as unknown, with a pointer to `list_projects`. A `project`
matching **more than one** component is refused as ambiguous with a request for an explicit `cwd` —
this is not a corner case, since a multi-repo environment normally has one `root` per repo.

## The interactive start seeds the first turn

`start_session` takes `initial_prompt?` and sends it as the ① body's `initialPrompt`; the worker
hands it to the launched Claude as that session's opening user turn
([the create's first instruction](../../worker/docs/sessions/first-instruction.md)). It is the only
work this adapter can give an interactive session at all — the drive tools below refuse one, and
surface ① carries no send route for that kind — so an unseeded start leaves a session idle until
someone types into it from Telegram or a terminal in the pod.

`start_headless_session` takes no seed: a headless client creates and then sends, so one there would
be a second way to do what `send_session_message` already does. Its own extra arguments launch the
session rather than seeding a turn — `resume` picks a conversation up
([session-conversation.md](session-conversation.md)), and `agent`, `model`, `reasoning_effort` and
`env_vars` choose what the session drives with (below).

## The headless start chooses what the session drives with

Beside `resume`, `start_headless_session` carries four launch knobs onto the ① create body:
`agent`, `model`, `reasoning_effort` (camelCased to `reasoningEffort` on the wire) and `env_vars`.
Each is optional. An absent `agent`, `model` or `reasoning_effort` is not sent at all, so nothing in
KubeCoder picks one: Claude's own configuration in the environment decides. A create that asks for
none of the six knobs sends **no body at all**, which is the same call the tool made before they
existed. The reply echoes `agent` and `model` off the create snapshot, which records them as the
request gave them — so a null there is Claude's own default, never a value KubeCoder resolved.

The pass-through list is `env_vars` and not `env`, because `env` is the environment id on every tool
(D153). It is an ordered list of `NAME=VALUE` strings merged onto the spawned `claude` process
environment, order and duplicate names preserved, and the tool **validates it before calling ①**:
a token must split on `=` into a non-empty NAME and a VALUE (which may be empty, and may itself
contain `=`), and NAME must not begin with `KUBECODER_`, the environment's own variable namespace.
Those are the in-pod `kc session create-headless` rules
([headless-cli.md](../../worker/docs/sessions/headless-cli.md)) restated here on purpose: the
contract calls `HeadlessCreateRequest.env` *already-validated* and the worker-side merge applies no
filter of its own, so a fleet path that skipped the check would open the hole the CLI closes.

Four of ①'s create fields stay unreachable from this surface — `disableSlashCommands`,
`strictMcpConfig`, `mcpConfig` and `enableCrossSessionMessaging`, all of them plumbing a driver
does not choose per session. The suite asserts the tool's schema **disjoint** from those four, so
exposing a fifth knob is a deliberate edit rather than a silent widening.

## The drive tools check the kind first

Each of the four drive tools calls `_require_headless` before doing anything: it fetches the status
snapshot and refuses an interactive session with a message naming the four tools and pointing at
`start_headless_session`. This costs one extra ① round-trip per drive call, bought deliberately —
forwarding a drive call to a tmux-backed session produces a confusing failure deep in the worker,
and the client cannot tell the kind without asking either. That one snapshot answers the caller's
optional conversation assertion too, checked first
([session-conversation.md](session-conversation.md)).

## Getting the answer back

`get_session_response` is the **sole** delivery path of a turn's response; nothing is pushed over
MCP ([polling only](adapter-shape.md#polling-only)). It long-polls on the adapter's one shared wait budget
(`waits.py`) — `wait_ms` defaults to **15 minutes** and is **clamped at 60**, never refused. The
default is large on purpose: one call then covers a whole turn, and a headless client burns the
fewest round-trips and tokens. The transport imposes neither number — the
[streaming client](http-timeouts.md) has no total ceiling — they are the budget every held call on
this surface shares with the [env tools' `wait`](../../docs/api/controller-api.md). A caller that
would rather stay responsive passes a small `wait_ms` and re-polls.

The one exception is the **in-fleet interactive caller** (D277). An interactive session in a
`fleetAdmin` environment calls with two identity headers, which the send and the response forward to
① as received. ① decides whether it nudges that caller and says so with `KubeCoder-Nudge: pending`
([controller-api.md](../../docs/api/controller-api.md#the-nudged-caller--send-and-response-d277)).
For such a caller `get_session_response` ignores `wait_ms` and answers at once: the result, a
refusal, or `pending` with the text "Response not ready yet; you'll be notified in this session when
it is available. Do not poll." The send answers `{notice}`, saying the same. The nudge travels
controller → worker → Claude's inbox, outside the MCP surface. A sub-agent sends its session's
headers, so it is answered the same and the nudge reaches the main session. When the kind check's
status read meets the headless session's worker unreachable, the tool asks ① for the response
anyway, without a wait, and answers `pending` once ① holds the note. Any other answer — a caller ①
does not nudge, or a worker back by then — leaves the status read's refusal standing.

The terminal `ResultEvent` maps to `{turn, state, text}`:

| `state` | Meaning |
| --- | --- |
| `done` | the turn finished |
| `error` | the result is flagged `is_error` |
| `interrupted` | the turn was interrupted |
| `running` | no terminal result within `wait_ms` — re-poll; `turn` and `text` are null |
| `pending` | an in-fleet interactive caller's response is not ready; it is nudged when it is — no re-poll; `turn` is null, `text` says so |

`get_session_log` is the forensic path, returning the condensed lines joined into one blob. Its two
arguments do not mean what their names suggest independently: **`head` is the line count** and
**`tail` is a direction flag**. `head=50, tail=false` reads the first fifty lines; `head=50,
tail=true` reads the last fifty; `head` absent reads everything. There is no raw-JSON option.
