# Watching KubeCoder's event channels live

Three ways to observe and drive the worker→controller→bot chain from outside, with no Telegram client
and no signed-in Claude in the pod: subscribe to the worker's notifications stream, watch its in-pod
setup-progress level, and speak MCP to the worker directly. All three are read/write against a live
env pod — see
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
payload's `kind`, a closed set of exactly three: `clear`, `notification`, `status-changed`.
(Grepping the stream for an `agent.` prefix finds nothing; `AgentNotificationForward` is the model
name, not the wire value.) A `: keepalive` comment every 20 seconds holds the connection open.
Delivery is best-effort with no replay, so subscribe *before* driving the action you want to see.
The stream's semantics are [notifications.md](../../worker/docs/api/notifications.md).

Drive actions through the controller API — a session create, a tunnel start/stop, an in-pod
`tmux kill-session` — and watch the frames arrive. The same events feed the controller's
`WorkerStatusCache`, which is what it re-emits to the bot as surface-② callbacks, so frames on this
stream prove the worker→controller half of the chain end to end. The final bot→Telegram render is
the operator's eyeball ([live-verification.md](live-verification.md)).

## Watching the advisory setup-progress level

The worker's other SSE channel sits on the **unauthenticated localhost bind** `127.0.0.1:44556`, so
it needs no token and no port-forward — run the `curl` from inside the env pod's `dev` container:

```bash
curl -sN http://127.0.0.1:44556/local/setup/events
```

It frames a **level**, not a stream of events, and that is the property to check: the first frame of
every connection carries the current phase, so a fresh connect long after setup ended answers
`data: {"phase":"finished"}` straight away, and reconnecting repeatedly after completion answers
`finished` every time without re-announcing a transition. `finished` also means the controller has
already been served the sequence's final status, so `GET /environments/{envId}` on surface ① carries
whatever setup produced by the time that frame arrives — the two are worth checking as a pair.
Semantics: [setup-progress-channel.md](../../worker/docs/api/setup-progress-channel.md).

To force the interesting case, add a package name that does not exist to a throwaway env's
`.kubecoder/config.yaml` `packages:` list and restart it: the advisory step fails,
`Environment.issues` gains the setup-failure warning, and the level flips.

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

The server advertises exactly two tools, driven from `worker/internal/contracts/tooldefs.json`:
`notification` (one required `message` argument, Telegram HTML-style markup allowed) and `clear` (no
arguments). Both handlers do nothing but forward onto the same hub the SSE stream above subscribes
to, so a raw `tools/call` here exercises the whole worker→controller→bot chain, standing in for
Claude. The tool surface itself is [mcp-server.md](../../worker/docs/api/mcp-server.md).
