# Four HTTP clients, four timeouts

The adapter's calls have wildly different durations: an env lookup answers in milliseconds, a test
run takes minutes, a headless Claude turn is unbounded, and an env call carrying a `wait` is held by
the controller until the environment is there. One timeout cannot serve them, so `build_context`
creates **four** `httpx.AsyncClient`s and wraps each in its own
[`ControllerClient`](controller-client.md). All four are registered on `AdapterContext.http_clients`
so `aclose()` tears down every one.

Which client a tool rides is a **correctness** property, not tuning: on the wrong client a healthy
call is killed mid-flight and surfaces as a spurious `503 controller-unreachable`. The tests prove
it by recording each transport separately and asserting the others saw nothing
(`tests/test_project_tools.py`'s `test_run_verbs_ride_long_client_with_verb_path`, `tests/test_session_tools.py`'s `test_response_rides_dedicated_streaming_client`,
`tests/test_env_tools.py`'s `test_wait_forwards_the_level_and_budget_on_the_long_client`).

| Client | Timeout | Ridden by |
| --- | --- | --- |
| `controller` | `CONTROLLER_TIMEOUT_SECONDS` = 15s | every env tool that does **not** wait, the `list_projects` GET, the session lifecycle and the buffered drive calls, every timer tool and every file tool |
| `project_controller` | `read` 630s (`PROJECT_COMMAND_TIMEOUT`) | the four project run verbs |
| `sessions_stream_controller` | `read` 60s, no total ceiling (`RESPONSE_STREAM_TIMEOUT`) | `get_session_response` alone |
| `env_wait_controller` | `read` 3960s (`ENV_WAIT_TIMEOUT`) | an env tool call carrying `wait=ready\|settled` |

Only `read` is stretched on the three specialised clients; `connect`, `write` and `pool` stay at 5s.
A slow *connect* is a broken network either way, and lengthening it would only delay the report.

## Why 630s for the run verbs

`POST /environments/{envId}/projects/{verb}` is buffered: the controller holds the connection open,
with no heartbeat, for as long as `kc project <verb>` runs in the env pod, then returns one JSON
body. Each hop must be looser than the hop it wraps, so the innermost bound is the one that fires
and the error stays attributable. The adapter sits one hop north of the controller's own 600s
ceiling, so 630s clears it. The full ladder, including the nginx front door above both, is in
[the controller-ingress doc](../../docs/platform/controller-ingress.md).

## Why 3960s for a held env call

An env call carrying [`wait=ready|settled`](../../docs/api/controller-api.md) is buffered the same
way, and for far longer: the controller holds it, nothing on the wire, until the environment reaches
the level or the budget runs out. The same rule therefore applies — ① caps a wait at 3600s
(`MAX_WAIT_MS`), the controller pod's ingress sidecar at 3900s, and this client at 3960s, so **①'s
own cap is what answers a long wait** and the answer is a snapshot rather than a transport failure.

The split matters as much as the number. `wait=none` is the default on all five wait-bearing tools,
and it sends no `wait` query at all, so those calls stay on the 15s buffered client — where an
unreachable controller is still reported in seconds instead of an hour. Only a call that actually
waits crosses to `env_wait_controller` (`client_for` in `tools/environment.py`).

## Why 60s — and no ceiling — for the response stream

The headless response endpoint is SSE, not a buffered body, and the rules are inverted. The worker
holds it open indefinitely and emits a `: keepalive` heartbeat every 20s; the controller proxies it
with no total ceiling of its own. So the adapter needs the opposite of a long total timeout: it
needs a `read` timeout that merely **exceeds the heartbeat cadence**, and no total timeout at all.

60s is roughly three heartbeats — enough that a quiet-but-alive turn is never mistaken for a dead
connection, short enough that a genuinely dead stream is noticed. Because there is no total ceiling,
the transport bounds the [long-poll](session-tools.md) not at all: its 15-minute default and
60-minute cap are the adapter's own shared wait budget (`waits.py`), not a limit of this client.

Sharing the 15s buffered client here would kill every turn that thinks for more than 15 seconds.
