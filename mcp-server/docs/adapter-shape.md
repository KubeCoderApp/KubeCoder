# What the adapter is

The MCP server is a **second client of controller surface ①** — the Telegram bot's structural twin
(D151). The bot turns operator taps into ① calls; this turns an autonomous MCP client's tool calls
into the same ① calls. Everything it exposes already exists on ①, so adding a tool is wiring, never
new behaviour.

Do not confuse it with the **in-pod** MCP server under `worker/internal/mcp` (D074), which faces
south on loopback inside an env pod and serves the Claude running *in* that pod. This one faces
north, runs as its own Deployment, and serves whoever presents a credential its
[north gate](authorization.md) admits — what separates the two is the leg and the credential, not
where the caller sits. One of those callers is itself in a pod: an environment granted the
`fleetAdmin` capability is handed this adapter's endpoint and its static shared bearer, and the
Claude the worker launches there calls this surface, over the network and for the whole fleet,
beside the loopback server it still has. That reach is the bearer's, not the pod's — the per-env
self-action token the same pod holds stays bounded to its own environment
([topology.md](../../docs/architecture/topology.md), D101). See
[the worker's in-pod surface](../../worker/docs/api/mcp-server.md).

## The three rules that keep it thin

- **No business logic.** A tool body resolves its arguments, makes its ① call — preceded by a read
  where a guard or the reply needs one — and shapes the reply. Any judgement about what an operation *means* belongs in the controller, behind ①.
- **No state**, with one exception behind the north gate: the [token verifier](authorization.md)
  caches the issuer's signing keys rather than fetching them per request. It subscribes to nothing
  and caches nothing else; every tool call reads what it needs. Two consecutive calls share nothing
  but the HTTP clients and that key set, so nothing has to be reconciled or invalidated. That is
  where the twin framing stops: the bot holds a fleet because it must decide what to *tell* an
  operator, and this adapter's caller polls for outcomes instead.
- **No worker.** The adapter reaches environments, projects and sessions only through ①; it never
  dials an env pod, and it holds no worker token. The controller stays the single enforcement point
  (D043).

It also never imports `kubecoder_bot`. The two apps are siblings, not layers: the adapter carries its
own [controller client](controller-client.md), which grows project and session methods the bot never
gets.

## Polling only

The surface has no server→client channel. There is no notification, subscribe or watch tool, and
nothing is pushed over MCP — a caller learns an outcome by calling a tool for it, which is why both the
headless turn result and an environment reaching `ready`/`settled` arrive through a call the
controller **holds open** ([session tools](session-tools.md),
[timeouts](http-timeouts.md)) rather than through a push. A held call is still one ① call answered
once, so it costs the surface neither a subscription nor a second predicate: the readiness judgement
is the controller's (D151). This is a promise to
the client, not an implementation detail, so the test suite asserts that no registered tool name
looks like a push (`tests/test_session_tools.py`'s `test_polling_only_no_notification_tool`).

One push exists, and it does not travel over this surface (D277). An interactive session in a
`fleetAdmin` environment names itself on its fleet calls, and is told in its own Claude session when
a headless response it asked for is available: the controller writes that nudge through the
caller's worker into Claude's cross-session inbox. The adapter forwards the two identity headers and
renders what ① answers; the judgement of who is nudged is ①'s. The one exception this writes into
the rule: `get_session_response` ignores the wait for such a caller and answers at once
([session tools](session-tools.md#getting-the-answer-back)).

That promise is what lets the transport be [stateless](transport.md), which in turn is what lets the
Deployment scale and sit behind an ordinary Service.

## The object graph

Startup is four constructors, each taking the previous one's product
(`main.py`, `context.py`, `server.py`):

1. `load_settings()` reads the whole [configuration](configuration.md) from the pod environment.
2. `build_context(settings)` builds `AdapterContext` — the settings, the four controller clients and
   the list of raw `httpx` clients backing them ([why four](http-timeouts.md)), and the registry of
   tool calls in flight that shutdown answers ([deployment](deployment.md#in-the-cluster)).
   `aclose()` tears down every registered client.
3. `build_server(context)` creates the one `FastMCP`, registers every
   [tool family](tool-surface.md) onto it, and adds the three
   [public routes](transport.md#the-public-face) and the [two probes](transport.md#the-two-probes)
   beside them.
4. `build_app(context)` wraps that in the Streamable-HTTP ASGI app behind the one inbound
   [gate](transport.md) the settings select — which covers every path but those five;
   `build_uvicorn_server(app, context)` puts it under the uvicorn server `main` runs.

`main` **fails fast** when `KUBECODER_CLIENT_TOKEN` is unset (`main.py`'s `_require_client_token`) rather than starting a
server whose every tool call would fail: the adapter is nothing without the ① bearer, and a startup
error names the missing Secret while a first-tool-call error would not.

Tests construct an `AdapterContext` directly, which is why the wiring lives in `build_context`
rather than in `main`.
