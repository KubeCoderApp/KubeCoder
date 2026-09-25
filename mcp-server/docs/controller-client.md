# The controller client

`controller_client.py` is the **only** place that knows how to talk HTTP to the controller. Every
① call a tool makes is one method call on it; nothing else in the adapter constructs a URL, sets or
reads a ① header, or reads a status code. The surface it speaks is specified in
[`api/controller-api.md`](../../docs/api/controller-api.md).

`ControllerClient` wraps one `httpx.AsyncClient`, prefixes the configured base URL, and sends
`Authorization: Bearer <client_token>` on every request. Four instances exist, differing only in the
client they wrap — see [timeouts](http-timeouts.md).

The headless send and response read take one more argument, `caller`: the caller-identity headers
the tool call arrived with (`X-Kubecoder-Environment-Id`, `X-Kubecoder-Session-Name`), forwarded to
① as received, and both read ①'s `KubeCoder-Nudge` answer back. `send_session_message` returns
whether ① holds a nudge for the caller; `stream_session_response` returns it as `nudge_pending`
beside the result ([session tools](session-tools.md#getting-the-answer-back)).

## Wire models pass through verbatim

Every method returns the shared `kubecoder_contracts` model unchanged — `Environment`,
`EnvironmentListResponse`, `RepoCleanupResult`, `ProjectCommandResult`, `SessionListResponse`, … A
list route's envelope is returned as the envelope, never unwrapped to its items: the client does no
remodelling on the way in, and shaping a reply is the tool's job ([tool surface](tool-surface.md)).
Create, start, reset and restart return `EnvOpReply` — ①'s `Environment` beside the
`KubeCoder-Wait` value a held call answers with, `None` on a call that did not wait. A held reply
without the header raises; nothing reads a default in its place.

Request bodies are built the same way, from the contracts request models via
`model_dump(by_alias=True)`, never hand-written dicts. A body is omitted entirely rather than sent
with nulls when the ① call takes no arguments — `start_session` dumps its request model and sends the
result only if some field survived, so a start with neither a `cwd` nor a first instruction carries
no body, and the bodyless POSTs (`stop`, `kill`, `start`, `reset`, `repos/cleanup`, `interrupt`) send
none at all.

## Every failure becomes one exception type

`ControllerError(status, problem)` carries the parsed `Problem`, so the tool layer can present a
stable `type` slug to the caller ([error mapping](error-mapping.md)). Three paths produce it:

- **A non-2xx with a problem+json body** — parsed into `Problem` and re-raised.
- **A non-2xx with something else** (a proxy error page, say) — a `Problem` is *synthesised* with
  `type="internal"` and the response's reason phrase, so a caller never sees a parse failure
  instead of the error that actually happened.
- **A transport failure** — connection refused, DNS failure, a client-side read timeout. These
  never produced an HTTP status, so they cannot go through the response path at all; `_request`
  wraps them into a synthesised `503 controller-unreachable` `Problem`. A controller that is down
  therefore surfaces as a clean refusal rather than an `httpx` traceback.

One status is swallowed: `delete_environment` treats **404 as success** and returns `None`, because
an environment that is already gone satisfies the request.

## The response stream

`stream_session_response` is the one method that does not buffer. It opens the ① headless response
SSE with `client.stream(...)`, checks the status before reading any frame (a non-200 is read and
raised as an ordinary `ControllerError`, exactly like the buffered methods), then walks
`aiter_lines()` to a single outcome, returned as `ResponseReply.result`:

- `event: result` → the terminal `ResultEvent`.
- `event: incomplete` → `None` — the bounded wait expired with the turn still running.
- a stream that ends with no terminal frame → `None`, which is also what an empty stream answered
  with `KubeCoder-Nudge: pending` reads as.
- `event: log` frames are **skipped**; `get_session_log` is the forensic path, so the streaming
  consumer does not accumulate them.
- `: keepalive` comment lines are ignored — they exist only to hold the stream open.

It must ride the dedicated streaming client. [Timeouts](http-timeouts.md) explains why.

## It is the bot's client, copied — not shared

The bot has a file of the same name and shape. They are deliberately **separate**: the adapter must
not import `kubecoder_bot` ([adapter shape](adapter-shape.md)), and its client carries nine session
methods, two project methods and three timer methods (list, get and create) the bot has no use for.
When ① changes in a way both consumers see, both files change; that duplication is the price of two
independently evolving north clients, and it is smaller than a shared package neither owns.
