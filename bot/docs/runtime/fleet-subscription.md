# The fleet subscription (surface ①)

`FleetSubscriber` (`stream.py`) is the bot's one long-lived connection to the controller's
`GET /stream`, started from the [lifespan](http-service.md) and cancelled by it. Nothing is pushed at
the bot: it dials, and it holds the connection for as long as the controller keeps it. The wire's
frame kinds and delivery policies are the contract's
(`../../../docs/api/controller-api.md`, §`GET /stream`); what follows is what the bot does
with them.

## The connect sequence is subscribe, then fetch

`_consume` opens the stream, resets the backoff, runs the seed
([`EventRenderer.seed`](event-rendering.md)), and only then reads frames. The order is the point: a
change landing between the two queues on the already-open socket and is applied against the baseline
the seed established, rather than being lost. **No frame renders before the seed returns** — a bot
alerting against an empty baseline would call the whole fleet new.

A dropped stream repeats the whole sequence, so the same fetch is what reconciles whatever moved
while the bot was away. That fetch **replaces** the held fleet rather than merging into it
([fleet-view.md](fleet-view.md)), and the seed repaints what it reconciled — silently and by edit
alone, so each chat's live message follows it without anything being alerted
([event-rendering.md](event-rendering.md)).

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
idempotent, so a redelivered frame folds to the same state and there is nothing to de-duplicate —
no frame ids, no seen-set, no high-water mark by time. The concurrency that does remain is a Telegram
handler writing a UI chat's live message beside the stream's deferred repaint of it, which is what
that chat's lock, `ChatLive.lock`, covers ([event-rendering.md](event-rendering.md)).

The parser is deliberately forgiving in two places, both because dropping the connection would cost
more than dropping the frame: a frame kind this build does not know is logged and skipped, and one
whose payload does not validate is logged and skipped. A kind the bot knows and has no use for —
`usage`, which the controller sends on every connect and after every usage poll — is in
`_IGNORED_KINDS` and dropped unparsed and unlogged. The seven kinds it does use map straight onto
the renderer's seven entry points — `state` → `handle_state`, `gone` → `handle_gone`, `sessions` →
`handle_sessions`, `notification` → `handle_notification`, `enrollment` → `handle_enrollment`,
`timer` → `handle_timer`, `timer-gone` → `handle_timer_gone`
([event-rendering.md](event-rendering.md)).

**Adding a kind is the `Frame` union, the wire-kind→model map, a branch in `_deliver` and the
renderer's entry point — and the branch is the one that bites.** The union is declared **once**, so
the map and `_parse`'s return type widen together rather than one of them quietly claiming the older
set. The ladder in `_deliver` then needs an **explicit branch per member and no fallthrough**: it
ends without a bare `else`, so a kind added to the map but not to the ladder reaches no handler at
all instead of being handed to the last arm's. The repo carries no type checker, so neither a stale
annotation nor a misroute is caught by any gate — a test that each frame kind reaches its own handler
is what stands in for one ([../testing.md](../testing.md)).

A frame the stream cut in half is dropped rather than parsed: a complete frame ends with its blank
line, and nothing resends it. A truncated `state` frame is recovered by the reconnect's own seed
fetch, and a truncated `enrollment`, `sessions` or `timer` by the connect seed the controller sends
every still-pending request — and every env's session set, and every timer — in; a truncated `notification` is lost, the
controller's cursor having advanced as it went out.

## The bot keeps no position

`id:` is read and discarded. The controller holds each client's notification cursor, keyed by the
client its credential resolves to, and replays from it on connect — so the bot sends no
`Last-Event-ID` and remembers nothing across a reconnect. That is what lets an agent notification
emitted while the bot was restarting still reach the operator afterwards, and it is the reason the
bot can stay diskless ([fleet-stream.md](../../../controller/docs/surfaces/fleet-stream.md)).

The `enrollment`, `sessions` and `timer` kinds rest on the same property from the other direction:
the controller **seeds** those three channels on connect — every still-pending request, one whole
session set per environment, empty sets included, and one frame per timer. So a bot that restarted
inside a request's TTL posts a fresh prompt for it rather than leaving the operator with none, and
the session sets and timers the bot renders its Sessions and Timers screens from are re-established
by the reconnect rather than by a fetch. The timer seed has no end marker, which is why the renderer
clears the held timers before it arrives ([timers.md](timers.md)). A reconnect re-announces every
request the bot already posted, and the bot posts each request id once for the life of the process
([event-rendering.md](event-rendering.md)).

## Every collaborator is injected

The stream source, `sleep` and the `Backoff` are all constructor arguments, so the whole subscription
runs in tests with no network and no live loop ([../test-harness.md](../test-harness.md)).
