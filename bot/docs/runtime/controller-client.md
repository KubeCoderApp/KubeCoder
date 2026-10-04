# The controller client (surface ①)

`ControllerClient` (`controller_client.py`) is the only place HTTP-to-controller logic lives.
Handlers call typed methods; nothing else touches `httpx`.

It wraps one shared `httpx.AsyncClient` created at boot with a **15 s** timeout
(`CONTROLLER_TIMEOUT_SECONDS`), prefixes `settings.controller_url`, and sends
`Authorization: Bearer <client_token>` when a token is configured.

## Wire models pass through verbatim

Every method returns the shared `kubecoder_contracts` model — `Environment`, `TunnelStatus`,
`SessionOpResult`, `CapacityView`, `RepoItem`, `ClientItem` — with no remodelling. Envelope-shaped
responses are unwrapped to the thing the caller wants (`list_session_cwds` and `list_clients` unwrap
their response models), and that is the extent of it.

`list_environments` is the exception, and deliberately: it returns the whole
`EnvironmentListResponse`. The fleet envelope carries a second field beside `items` — the
`unprojectable` env-ids the controller could not project this time — and two callers need it: the
seed's departure diff, which without it reads a withheld env as a deletion
([fleet-view.md](fleet-view.md)), and the fetch-backed env-list render, which names the withheld ids
in the message it writes ([../ux/button-rows.md](../ux/button-rows.md)). Unwrapping to `items` would
drop the class at both.

There is **no session-list call**: an env's session set arrives on the fleet stream and the Sessions
screens render from what the bot holds ([event-rendering.md](event-rendering.md)). What remains on
the session side is the launch-cwd read and the ops.
This is what keeps `render.py` a function of the contract rather than of a bot-local view type.

## `open_stream` is the one method outside all of this

`open_stream()` is an async context manager over `GET /stream` that yields the response's SSE text
lines — `httpx` does not parse SSE, so the caller frames them itself
([fleet-subscription.md](fleet-subscription.md)). Two things about it differ from every other method,
and both are deliberate:

- **Its own timeout.** `STREAM_TIMEOUT` gives it a 60 s read window instead of the shared 15 s, ~3×
  the stream's own 20 s keepalive, so a healthy idle stream never trips while a stalled or half-open
  socket does.
- **It raises `httpx.HTTPStatusError`, not `ControllerError`.** A refused bearer has no operator
  waiting on it; its only consumer reconnects on every failure alike, so translating the failure into
  a renderable refusal would buy nothing.

It sends no `Last-Event-ID`: the controller holds this client's position.

## Every other failure becomes a `ControllerError`

`ControllerError(status, problem)` carries the parsed `Problem`, which is what lets the handler layer
render a refusal inline instead of raising. Three sources feed it:

- **A non-2xx with a `problem+json` body** — parsed straight through.
- **A non-2xx with something else** (a proxy error page, say) — a `Problem` is synthesised from the
  reason phrase and status, so rendering can never crash on a surprise body.
- **A transport failure** — connection refused, DNS failure, or a read timeout on the 15 s client
  timeout. `httpx.RequestError` never produced a status, so `_transport_error` synthesises a
  `controller-unreachable` `Problem` (503, with operator-facing detail). A controller that is simply
  down therefore renders through the same refusal path as a deliberate refusal, never as a bare
  traceback.

## The two deliberate status special cases

**`delete_environment` swallows a 404** and returns `None`. The controller treats delete-of-a-gone
env as success, and the bot follows; the caller backs out to the env list the card came from, as a
`gone` frame does ([../ux/navigation.md](../ux/navigation.md)).

**`approve_enrollment` / `deny_enrollment` translate a 404 into `False`** rather than raising. The
controller answers `404` once it no longer holds the request as pending — answered from another
chat's copy of the same prompt, or expired past its TTL — and that is a **terminal outcome
of the flow, not a refusal**: the caller renders the closed prompt in place of the controls. Every
other status still raises, which leaves the prompt's Approve and Deny in place to retry from when the
controller is merely down.

Every other method swallows nothing: `restart_environment`'s refusals — an invalid config, an
unreadable catalog, an env that is not running — all reach the generic refusal path, which already
prints the problem's title and detail, so the composition error arrives intact. `revoke_client` is
deliberately *not* `delete_environment`'s shape: a name with no record (`404`) and a
chart-provisioned one (`409`) both raise, because either means the screen the operator tapped no
longer describes the store.

`cleanup_repo` is worth noting for the same reason in reverse: an env with nothing left to remove is
a `200` with the env unchanged, so "nothing to do" is success, and only a genuine `409` — a copy
whose location the controller refuses to delete — raises.

## The clients section has exactly two calls, and must gain no third

`list_clients()` and `revoke_client(name)`. There is **no mint call and there must not be** — a
minted credential is displayable exactly once (D224), so a bot control that minted one would write it
into Telegram history. Minting is route-only
([client-credentials.md](../../../controller/docs/architecture/client-credentials.md)).

The enrollment pair (`approve_enrollment`, `deny_enrollment`) is separate and holds the same line
from the other side: the credential an approval mints never comes back here — it waits for the asking
machine's own unauthenticated poll, which burns it — so nothing in either section can put a
credential in a chat. The enrollment **status** route is deliberately absent from this client: a bot
poll would burn that one handoff.

## The timers section has exactly two calls

`delete_timer(timer_id)` and `run_timer(timer_id)`. There is no list or get — the bot holds every
timer off the fleet stream's timer channel ([timers.md](timers.md)) — and no create: a prompt is not
authored on a phone. `delete_timer` is deliberately not `delete_environment`'s shape either: an
unknown id's `404` raises, because the screen the operator tapped no longer describes the timers.
`run_timer`'s `409` while a run is in flight raises into the generic refusal path.

## Bodies

Request bodies are built from the contract's request models and dumped `by_alias=True`
(`CreateEnvironmentRequest`, `RenameEnvironmentRequest`, `SessionStartRequest`); the
bot never hand-writes a JSON dict. The lifecycle verbs — `restart_environment` among them — are
body-less POSTs with nothing to choose.
`start_session` sends **no body at all** when no cwd was chosen, which is byte-for-byte the
cwd-less request the worker already handled; a chosen cwd is sent as a `SessionStartRequest`.
`rename_environment` sends the operator's text verbatim, including the empty string for a clear —
trimming and the whitespace-only-means-clear rule are the controller's.
