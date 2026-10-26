# Watching KubeCoder's event channels live

Four ways to observe and drive the worker→controller→bot chain from outside, with no Telegram client
and no signed-in Claude in the pod: subscribe to the worker's notifications stream, watch the
controller's pushed environment state per env or fleet-wide, and speak MCP to the worker directly.
All four are read/write against a live env pod — see
[live-verification.md](live-verification.md) for the access spine and the throwaway-env discipline.

## Subscribing to the worker's notifications stream

The worker serves `GET /notifications` as SSE on the **control port `44555`** (the listener binds
`0.0.0.0`, so it is reachable on the pod IP), behind the **per-env control token** — Secret
`<env-id>-control`, key `controlToken`, base64:

```bash
CTL=$(cexec iac kubectl -n kubecoder-prd get secret <env-id>-control -o jsonpath='{.data.controlToken}' | base64 -d)
cexec iac kubectl -n kubecoder-prd port-forward pod/<env-id> 44555:44555 &
curl -sN -H "Authorization: Bearer $CTL" http://127.0.0.1:44555/notifications
```

`kubectl` lives in the `iac` toolchain sidecar, not the dev container; the `&` backgrounds the
`cexec` client, and the `curl` runs in the dev container against the pod-scoped forward
([live-verification.md](live-verification.md)).

**Frames carry no `event:` name** — each is a bare `data: <json>`, and the discriminator is the
payload's `kind`, a closed set of exactly two: `notification`, `status-changed`.
(Grepping the stream for an `agent.` prefix finds nothing; `AgentNotificationForward` is the model
name, not the wire value.) A `: keepalive` comment every 20 seconds holds the connection open.
Delivery is best-effort with no replay, so subscribe *before* driving the action you want to see.
The stream's semantics are [notifications.md](../../worker/docs/api/notifications.md).

Drive actions through the controller API — a session create, an in-pod `tmux kill-session` — and
watch the frames arrive. The same events feed the controller's `WorkerStatusCache`, whose refreshed
projection then rides the controller's own streams, so frames here prove the worker→controller half
of the chain end to end. The final bot→Telegram render is the operator's eyeball
([live-verification.md](live-verification.md)).

## Watching the controller's pushed environment state

Surface ①'s `GET /environments/{envId}/state` is what an in-pod client holds instead of re-reading
the env. It needs no port-forward: the pod already carries the controller's URL, the env id and the
per-env self-action bearer, so run the `curl` from inside the env pod's `dev` container:

```bash
curl -sN -H "Authorization: Bearer $KUBECODER_ENV_TOKEN" \
  "$KUBECODER_CONTROLLER_URL/environments/$KUBECODER_ENVIRONMENT_ID/state"
```

Every frame is one `data:` line holding the **whole** `Environment` — the same JSON
`GET /environments/{envId}` answers — with a `: keepalive` comment line every 20s in between. The
property to check is that the first frame arrives immediately, before anything has changed: the
snapshot on connect is the only recovery path there is, since nothing is replayed. Drive a change
from another shell — a `kc session create`, a stop — and watch the next frame carry it. Semantics:
[env-state-stream.md](../../controller/docs/surfaces/env-state-stream.md).

To force the case the extension's setup spinner rests on, watch `setupRunning` across a fresh start:
it reads `true` while the controller is holding a worker status the sequence has not yet marked
final, and flips to `false` on the pull that carries the last one. Adding a package name that does
not exist to a throwaway env's `.kubecoder/config.yaml` `packages:` list and restarting makes that
sequence fail its advisory step, so `issues` gains the setup-failure warning on the way past.

## Subscribing to the controller's fleet stream

`GET /stream` is the bot's own channel — the whole fleet on one connection. It is a named client's
route, so it needs the controller port-forward and a client credential, both from
[live-verification.md](live-verification.md):

```bash
curl -sN -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18080/stream
```

The property to check first is that **no environment projection arrives on connect**: no `event: state`
frame is sent until something changes. The stream is not silent, though — the connect seed writes one
`event: usage` frame first, then one `event: sessions` frame per environment the controller holds a
session set for, empty sets included, and one `event: timer` frame per timer, in the same write as
the response headers. After that the `: keepalive` comment every 20s is the only
traffic until something changes. Drive a lifecycle action from another shell and watch `event: state`
frames carry the whole `Environment` per change, and an `event: gone` carry `{"envId": …}` on a
delete. Start or end a Claude session, or let one finish a turn, and watch that env's `event: sessions`
frame carry its whole set. Create a timer (`POST /timers`) and delete it again, and watch an
`event: timer` carry the whole `Timer`, then an `event: timer-gone` carry `{"timerId": …}`. The
`event: usage` frame carries the Claude subscription's usage reading, the same JSON
`GET /usage` answers; after the seed, a new one follows a poll only when the reading changed, so at
most one per poll — every 10 minutes, longer while it backs off. Two other
kinds ride the same subscription: `event: notification` replays an agent's message from this
client's cursor, and `event: enrollment` announces a parked client-enrollment request — that one is
seeded on connect too, from whatever is still parked.
Semantics: [fleet-stream.md](../../controller/docs/surfaces/fleet-stream.md).

**Borrowing the bot's credential moves the bot's cursor.** The controller keys each client's
notification position by the client its credential resolves to, and advances it as frames go out — so
a hand-run subscription under `client-token-bot` writes the position the *bot* resumes from on its
next connect. Live delivery to a connected bot is unaffected; what can shift is what it is handed
after a reconnect. [Mint a credential of your own](../../controller/docs/architecture/client-credentials.md)
instead — `POST /clients {"name": "<yours>"}` returns one, once, and `DELETE /clients/<yours>`
revokes it on the next request when you are done.

## Driving the worker's MCP tools directly

The worker's mid-session MCP tools can be exercised **without a working in-pod Claude** by speaking
MCP to its loopback server. It binds `127.0.0.1:44557` with no bearer — the loopback bind excludes
off-pod callers but not co-pod ones ([pod-internal-trust.md](../platform/pod-internal-trust.md)) —
and serves the Streamable-HTTP transport. `/mcp` is the registration convention; the handler is
mounted at the root, so it answers on any path.

From inside the env pod's `dev` container:

1. `POST /mcp` `initialize` — capture the `Mcp-Session-Id` response header.
2. `POST /mcp` `notifications/initialized`, carrying that session id.
3. `POST /mcp` `tools/call`.

Every POST must send `Accept: application/json, text/event-stream` — the transport rejects a
request that offers only one of the two.

The server advertises two tools, driven from `worker/internal/contracts/tooldefs.json`:

- **`notification`** takes one required `message` argument, with Telegram HTML-style markup allowed.
  Its handler does nothing but forward onto the same hub the SSE stream above subscribes to, so a raw
  `tools/call` here exercises the whole worker→controller→bot chain, standing in for Claude.
- **`queue_resume_nudge`** takes no argument and identifies its caller instead: it reads a tmux
  session name off the `X-Kubecoder-Session-Name` header **of the `tools/call` request itself** — not
  of the `initialize` that opened the MCP session — and flags that session's registry row to be
  resumed with a nudge at the next boot. A hand-driven call must therefore set that header, naming a
  session the registry tracks. Send none and the tool answers `the calling session could not be
  identified; no nudge was queued`; name a session the registry does not track and it answers `the
  calling session is not a tracked session; no nudge was queued`. Both are tool-level errors that
  write nothing. On success it answers `nudge queued; this session will be resumed after the next
  restart`, and the flag stays on the row until a boot restore consumes it.

The tool surface itself is [mcp-server.md](../../worker/docs/api/mcp-server.md).
