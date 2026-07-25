# Three HTTP clients, three timeouts

The adapter's calls have wildly different durations: an env lookup answers in milliseconds, a test
run takes minutes, and a headless Claude turn is unbounded. One timeout cannot serve all three, so
`build_context` creates **three** `httpx.AsyncClient`s and wraps each in its own
[`ControllerClient`](controller-client.md). All three are registered on `AdapterContext.http_clients`
so `aclose()` tears down every one.

Which client a tool rides is a **correctness** property, not tuning: on the wrong client a healthy
call is killed mid-flight and surfaces as a spurious `503 controller-unreachable`. The tests prove
it by recording each transport separately and asserting the others saw nothing
(`tests/test_project_tools.py:121`, `tests/test_session_tools.py:459`).

| Client | Timeout | Ridden by |
| --- | --- | --- |
| `controller` | `CONTROLLER_TIMEOUT_SECONDS` = 15s | every env tool, the `list_projects` GET, the session lifecycle and the buffered drive calls |
| `project_controller` | `read` 630s (`PROJECT_COMMAND_TIMEOUT`) | the four project run verbs |
| `sessions_stream_controller` | `read` 60s, no total ceiling (`RESPONSE_STREAM_TIMEOUT`) | `get_session_response` alone |

Only `read` is stretched on the two specialised clients; `connect`, `write` and `pool` stay at 5s.
A slow *connect* is a broken network either way, and lengthening it would only delay the report.

## Why 630s for the run verbs

`POST /environments/{envId}/projects/{verb}` is buffered: the controller holds the connection open,
with no heartbeat, for as long as `kc project <verb>` runs in the env pod, then returns one JSON
body. Each hop must be looser than the hop it wraps, so the innermost bound is the one that fires
and the error stays attributable. The adapter sits one hop north of the controller's own 600s
ceiling, so 630s clears it. The full ladder, including the nginx front door above both, is in
[the controller-ingress doc](../../docs/platform/controller-ingress.md).

## Why 60s — and no ceiling — for the response stream

The headless response endpoint is SSE, not a buffered body, and the rules are inverted. The worker
holds it open indefinitely and emits a `: keepalive` heartbeat every 20s; the controller proxies it
with no total ceiling of its own. So the adapter needs the opposite of a long total timeout: it
needs a `read` timeout that merely **exceeds the heartbeat cadence**, and no total timeout at all.

60s is roughly three heartbeats — enough that a quiet-but-alive turn is never mistaken for a dead
connection, short enough that a genuinely dead stream is noticed. Because there is no total ceiling,
the caller's `wait_ms` can be arbitrarily large without the client cutting it short, which is what
makes the [long-poll](session-tools.md) default of ten minutes safe.

Sharing the 15s buffered client here would kill every turn that thinks for more than 15 seconds.
