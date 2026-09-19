# The HTTP service: lifespan and health

`create_app(context)` (`app.py`) builds the FastAPI application. The bot's **only** inbound HTTP
surface is its two health probes — nothing dials it. Everything else is outbound: Telegram by
long-polling, and the controller by REST plus the
[fleet subscription](fleet-subscription.md), both driven from this lifespan.

Because nothing dials it, the bot has no Kubernetes Service of its own. The container port exists for
the kubelet's probes, which reach the pod directly.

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
3. **Starts the fleet subscription** as a task. It is not awaited and cannot fail the boot: a
   controller that will not answer is a reconnect at the backoff cadence
   ([fleet-subscription.md](fleet-subscription.md)).
4. `application.start()` then `updater.start_polling()`.

Shutdown reverses it: cancel and join the subscription under a bounded wait, stop the updater if
running, stop the application if running, `shutdown()`, then close the HTTP clients held on the
context. uvicorn runs that shutdown only after draining its open connections, and `main.py` bounds
the drain at `GRACEFUL_SHUTDOWN_TIMEOUT = 10s` (`timeout_graceful_shutdown`), the controller's value
([startup-and-daemons.md](../../../controller/docs/architecture/startup-and-daemons.md#shutdown)):
whatever is still running then is cancelled rather than holding a signalled pod until Kubernetes
kills it. The bound must stay inside the pod's termination grace — the chart sets none, so
Kubernetes' 30s default.

## What the startup pull is, and is not

The subscription's own connect sequence fetches `GET /environments` once the stream is open, and that
fetch is the **baseline** every later decision is taken against — not a restore. The bot keeps no
durable store, so every connect re-reads the fleet whole rather than remembering it (D024,
[fleet-view.md](fleet-view.md)). On a **re**connect that same fetch is also what repairs the screen:
the seed edits the cards and lists it finds tracked onto the fleet it adopted
([event-rendering.md](event-rendering.md)). What it does not restore is the announcements — a change
that landed while the bot was away is adopted, rendered and never spoken. The envs' session sets and
the timers ride the same connect, off the stream's own seed rather than off that fetch
([fleet-subscription.md](fleet-subscription.md)). There is no periodic
reconcile either: PTB's `JobQueue` is disabled on the application the context builds, and the
operator's `Envs` / `/ls` fetches for themselves. Nothing else fetches for itself — the Sessions
and Timers screens render whatever the stream last pushed.

A restart therefore loses eight things, each with a defined recovery:

- **The held fleet.** Re-seeded by the next connect's fetch, silently — an env already failed at seed
  time is adopted without a message ([fleet-view.md](fleet-view.md)).
- **Env → message tracking.** The first `state` frame for an env with no tracked message broadcasts a
  fresh card to every allow-listed chat and tracks *that*, so the env re-attaches on its next change
  ([event-rendering.md](event-rendering.md)).
- **List → message tracking.** There is no fresh-broadcast path for the env list, so the one in a
  chat's scrollback simply stops refreshing; the next `Envs` tap sends a list and tracks that
  ([event-rendering.md](event-rendering.md)).
- **Session-screen tracking.** A message left showing a Sessions or Headless screen holds no claim
  after the restart, so the env's next `state` frame renders its card over it — which is what the
  operator would have got by backing out ([event-rendering.md](event-rendering.md)).
- **Timers-screen tracking.** A message left showing a Timers screen stops following the timers;
  the next **Timers** tap renders a list that does ([timers.md](timers.md)).
- **The held session sets.** Re-seeded by the next connect, one frame per env, empty sets included
  ([fleet-subscription.md](fleet-subscription.md)).
- **The held timers.** Re-seeded by the next connect, one frame per timer, and adopted silently: a
  skip or failure that landed while the bot was down is never announced ([timers.md](timers.md)).
- **The per-chat `chat_data` stashes.** A token-addressed tap made before the restart misses and
  degrades to the recovery terminal — a Timers tap to the Timers list; a half-finished create or
  rename restarts
  ([callback-data.md](callback-data.md)).

An agent notification emitted while the bot was down is the one thing a restart does **not** lose:
the controller holds this client's position in its notification log and replays from it on connect
([fleet-subscription.md](fleet-subscription.md)).

## Health probes

`GET /healthz` is unauthenticated and always `{"status": "ok"}` — it answers as soon as the process
serves. `GET /readyz` is unauthenticated too and returns 503 only when the bot is **meant** to be
polling (`enable_polling`) but its updater has died; a token-less boot is ready by definition, since
it is not supposed to poll. Neither probe reports on the fleet subscription: a dropped stream is a
reconnect, not an unhealthy pod.
