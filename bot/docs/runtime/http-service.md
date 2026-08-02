# The HTTP service: lifespan, health, and the event sink

`create_app(context)` (`app.py`) builds the FastAPI application. The bot's **only** inbound HTTP
surface is the surface-② sink plus two health probes; Telegram is reached **outbound**, by
long-polling driven from this lifespan.

That shape is what the chart's Service declares: a `ClusterIP`, set explicitly rather than left to
the API server's default, because the only caller is the controller POSTing callbacks from the same
namespace. The bot is never externally exposed and carries no nginx front.

## Startup

With no bot token the lifespan logs a warning and does nothing else — the offline boot described in
[../conventions.md](../conventions.md). With a token it, in order:

1. `application.initialize()`.
2. **Sets the profile chrome, best-effort.** `delete_my_commands()` clears any native `/` command
   menu a previous build may have registered — the entry surface is the reply-keyboard action bar
   ([../ux/navigation.md](../ux/navigation.md)), so there is no menu to keep, and the call is
   idempotent and safe on every boot. `set_my_description()` and `set_my_short_description()` set the
   empty-chat "What can this bot do?" blurb and the profile About line. All three sit in one
   `except Exception` block: they are cosmetic, and a failure is logged and never blocks boot.
3. **Calls `reconcile(controller)`** (see below).
4. `application.start()` then `updater.start_polling()`.

Shutdown reverses it: stop the updater if running, stop the application if running, `shutdown()`, then
close the HTTP clients held on the context.

## What the startup call actually does — and what it does not

`reconcile(controller)` (`context.py`) issues one `GET /environments`, logs how many environments came
back, and **discards the list**. Nothing is stored, no messages are tracked, no state is rebuilt. Its
observable effects are the log line and, on failure, a warning — the exception is swallowed so a
controller that is not up yet cannot stop the bot from starting.

So the bot does **not** restore anything at startup. It reconciles from the controller the only way a
stateless adapter can: **on demand**, when the operator taps `Envs` or types `/ls`, and from the
`Environment` snapshot each subsequent surface-② event carries.

A restart therefore loses three things, each with a defined recovery:

- **Env → message tracking.** The first event for an env with no tracked message broadcasts a fresh
  card to every allow-listed chat and tracks *that*, so the env re-attaches on its next event
  ([event-rendering.md](event-rendering.md)).
- **The seen-event id set.** Surface ② is at-least-once, so an event redelivered across the restart
  can render twice. It renders the same snapshot, so the cost is a duplicate message, not a wrong one.
- **The per-chat `chat_data` stashes.** A token-addressed tap made before the restart misses and
  degrades to the recovery terminal; a half-finished create or rename restarts
  ([callback-data.md](callback-data.md)).

## Health probes

`GET /healthz` is unauthenticated and always `{"status": "ok"}` — it answers as soon as the process
serves. `GET /readyz` is unauthenticated too and returns 503 only when the bot is **meant** to be
polling (`enable_polling`) but its updater has died; a token-less boot is ready by definition, since
it is not supposed to poll.

## `POST /callbacks` — the surface-② sink

Four steps, in this order:

1. **Validate the shared secret.** `Authorization: Bearer <callback_secret>`, compared with
   `secrets.compare_digest`. A missing or wrong secret is a `401` before anything is parsed.
2. **Validate the envelope.** A body that is not a valid `EventEnvelope` is a `400`.
3. **De-duplicate by `envelope.id`** through `state.mark_seen`. Surface ② is at-least-once, so a
   redelivered id must render at most once; a duplicate answers `{"status": "duplicate"}`.
4. **Ack fast, render after.** The render is queued as a FastAPI `BackgroundTask` and the endpoint
   returns `{"status": "accepted"}` immediately, so a slow Telegram call can never make the
   controller believe delivery failed and retry.

That last step is why event rendering is concurrent: every event gets its own background task on the
same loop, which is what [event-rendering.md](event-rendering.md) has to order, and what makes a
Telegram round-trip inside a handler interleavable with an incoming event.
