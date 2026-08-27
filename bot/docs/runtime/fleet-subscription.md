# The fleet subscription (surface ①)

`FleetSubscriber` (`stream.py`) is the bot's one long-lived connection to the controller's
`GET /stream`, started from the [lifespan](http-service.md) and cancelled by it. Nothing is pushed at
the bot: it dials, and it holds the connection for as long as the controller keeps it. The wire's
frame kinds and delivery policies are the contract's
(`../../../KubeCoderSpecs/api/controller-api.md`, §`GET /stream`); what follows is what the bot does
with them.

## The connect sequence is subscribe, then fetch

`_consume` opens the stream, resets the backoff, runs the seed
([`EventRenderer.seed`](fleet-view.md)), and only then reads frames. The order is the point: a change
landing between the two queues on the already-open socket and is applied against the baseline the
seed established, rather than being lost. **Nothing renders before the seed returns** — a bot
announcing against an empty baseline would call the whole fleet new.

A dropped stream repeats the whole sequence, so the same fetch is what reconciles whatever moved
while the bot was away. That fetch **replaces** the held fleet rather than merging into it
([fleet-view.md](fleet-view.md)).

## Every failure is a reconnect (D142)

`_dial_once` catches everything short of cancellation — a refused bearer, a transport error, a read
timeout, a failed seed, a frame that will not parse — logs it and returns, and `run` sleeps the
backoff and dials again. The subscription is the bot's only source of change, so nothing here may
kill the task; there is no path on which the bot goes quiet and stays quiet.

`Backoff` doubles from `BACKOFF_BASE_SECONDS = 0.5` to `BACKOFF_CAP_SECONDS = 30`, and resets on a
successful connect so a healthy reconnect returns to base cadence.

The stream runs under `STREAM_TIMEOUT` rather than the client's 15s request budget
([controller-client.md](controller-client.md)): a 60s read window, ~3× the stream's own 20s
keepalive, so a stalled or half-open socket trips `httpx.ReadTimeout` and re-dials while a healthy
idle stream never does.

## Frames are dispatched one at a time, in arrival order (D142)

That single-task, in-order dispatch is the whole ordering guarantee the renderer needs, and it is why
nothing in the bot serializes per env. A `state` frame carries the whole environment and is
idempotent, so a redelivered frame renders the same card and there is nothing to de-duplicate — no
frame ids, no seen-set, no high-water mark by time. The concurrency that does remain is a Telegram
handler rendering beside the subscription, which is what `BotState.list_lock` covers
([event-rendering.md](event-rendering.md)).

The parser is deliberately forgiving in two places, both because dropping the connection would cost
more than dropping the frame: a frame kind this build does not know is logged and skipped, and one
whose payload does not validate is logged and skipped. The three kinds it does know map straight onto
the renderer's three entry points — `state` → `handle_state`, `gone` → `handle_gone`, `notification`
→ `handle_notification`.

A frame the stream cut in half is dropped rather than parsed: a complete frame ends with its blank
line, and nothing resends it. A truncated `state` frame is recovered by the reconnect's own seed
fetch; a truncated `notification` is lost, the controller's cursor having advanced as it went out.

## The bot keeps no position

`id:` is read and discarded. The controller holds each client's notification cursor, keyed by the
client its credential resolves to, and replays from it on connect — so the bot sends no
`Last-Event-ID` and remembers nothing across a reconnect. That is what lets an agent notification
emitted while the bot was restarting still reach the operator afterwards, and it is the reason the
bot can stay diskless ([fleet-stream.md](../../../controller/docs/surfaces/fleet-stream.md)).

## Every collaborator is injected

The stream source, `sleep` and the `Backoff` are all constructor arguments, so the whole subscription
runs in tests with no network and no live loop ([../test-harness.md](../test-harness.md)).
