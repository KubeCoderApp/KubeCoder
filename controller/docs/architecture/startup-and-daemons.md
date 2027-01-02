# Startup, shutdown and the daemon loops

The FastAPI lifespan brings its subsystems up in a fixed order, then tears them down. The order is
load-bearing — several steps read the live pod cache and would silently do nothing against a cold
one — so this doc is its single home; the docs for the individual subsystems describe what each pass
*does* and link here for where it sits. What gets *built* (and by whom) is
[wiring.md](wiring.md).

## The startup sequence

Each step below runs inside `create_app`'s `lifespan`, in this order.

1. **The usage poll** starts first: `usage.start()` creates its task, whose first poll runs at once.
   It touches no environment, so it waits on neither the warm nor the roll
   ([usage.md](../surfaces/usage.md)).
2. **The watch** starts next and warms the env cache — a blocking initial list, so it runs off-thread.
   Everything after this point may assume the cache reflects the cluster
   ([watch.md](../state/watch.md)).
3. **The tunnel-reservation reaper** runs a one-shot pass, then its loop starts. It runs *before*
   the stuck-env kick on purpose: that pass's orphan-folder sweep removes a metadata-less env
   remnant past its grace, and a reservation file inside such a remnant must be reclaimed before
   that removal deletes the only copy of its tunnel identity. The pass is disk-only, so it needs
   nothing warmed ([tunnel-reservations.md](../lifecycle/tunnel-reservations.md)).
4. **The stuck-env kick** runs a one-shot pass, the **departure detector is armed**, and then the
   kick's loop starts. The pass *must* run after the watch warms: a pre-warm pass reads every
   environment as pod-less and would mass-error healthy running ones
   ([stuck-env.md](../lifecycle/stuck-env.md)). The arming — `departure.close_boot_window()`, whose
   only caller this is — sits between the pass and the loop and nowhere else. Until it lands the
   detector takes no verdict at all, because the watch threads from step 2 open with a list-and-watch
   that re-delivers every surviving object as a synthetic `ADDED`, and a departure recorded off that
   burst latches an error that makes this same pass decline the bring-back for good
   ([departure.md](../lifecycle/departure.md)). It lands after the pass **returns** rather than
   before or during it: the bring-back is what disarms the detector honestly, since the start it
   issues clears the [pod-alive marker](../state/pod-alive-marker.md) the detector's second gate
   rests on — so arming any earlier re-opens the race for every env the pass has not yet reached.
   Between the arming and the loop, **every env whose pod carries a timer overflow lease is
   stopped** (`upgrade_roll.stop_leased`, awaited): a restart has ended every run, so each lease has
   lost its run. It reads the leases off the warm cache, and it must land before step 7, which must
   never restart a leased env
   ([upgrade-roll.md](../lifecycle/upgrade-roll.md#a-leased-env-is-stopped-not-rolled)).
5. **The notification subscribers** start last of the awaited steps. The cache is warm, so the
   running set is derivable, and this call actively dials every already-running env's worker SSE
   stream ([notifications.md](../surfaces/notifications.md)).
6. **The SSH host-identity loop and the HTTPS certificate loop** start after them, because the pass of
   each walks the worker-status cache and only the subscribers fill it — a pass before them would find
   nothing. Starting one is non-blocking (it creates a task), and pod-start pushes do not wait for it:
   the subscriber's `/status` re-pull carries those
   ([ssh-host-identity.md](../state/ssh-host-identity.md),
   [https-certificates.md](../state/https-certificates.md)).
7. **The upgrade roll** is **spawned, not awaited** (D156). It is the one startup pass whose cost
   is O(fleet), and uvicorn creates the listening socket only after this half of the lifespan
   *returns* — so awaiting it here would hold `:8080` closed for the whole roll, with every probe
   getting connection-refused rather than a `503`. Nothing is awaited after the spawn, so the pass
   cannot begin until the socket is open ([upgrade-roll.md](../lifecycle/upgrade-roll.md)).
8. **The timer loop** is started behind the roll: `timer_loop.start(after=roll)` creates its task and
   awaits nothing. The task waits for the roll to finish, because a run started under it would
   lose its pod mid-turn. It then runs the boot pass over the runs the last controller lost, timer
   runs and prompt runs both, and only then its first tick ([schedule.md](../timers/schedule.md)).
   No run of either kind picks an environment before that pass is done.

Two correctness predecessors are what keep the roll after steps 2 and 4 rather than at the top of
the lifespan. Run before the watch, it reads every env pod-less and rolls **nothing** — the exact
miss it exists to prevent. Run before the stuck-env kick, that pass would judge "stuck" against a
post-roll world. An env the kick has itself started is never rolled on top of: while its bring-up
runs it is pod-less or holds the job slot, and the pod it ends with is current: it carries this
controller's own stamp and the checksums of the secrets it has just started with — three of the roll's
five gates, in that order. Its position relative to the notification
subscribers carries nothing: that set converges through `on_env_changed`.

Steps 2–4 are blocking cluster and disk work and all run through `anyio.to_thread.run_sync`, so a
slow initial list never blocks the event loop the server is about to serve on; step 7 does the same
from inside its task.

`GET /readyz` reports the truth of this sequence rather than a flag: config loaded, the cluster
reachable, the env cache rebuilt by the watch's initial sync, and the watch threads alive
(`ControllerContext.readiness`). Any failing check makes it a `503`. The background roll is
deliberately **not** one of its checks — gating readiness on it would put the pod straight back
behind the window the spawn exists to remove.

## Three kinds of concurrency

The app is async FastAPI on uvicorn, but the `kubernetes` client and every disk read are
**blocking**, and the subsystems above are long-lived. Three mechanisms carry that, and picking the
wrong one is how the event loop stalls:

- **Request-path blocking work runs off the loop at the call site**, via
  `anyio.to_thread.run_sync`. Every route touching the store, the cluster or disk does this, and the
  per-env worker proxies resolve their target off-thread and then `await` the async `httpx` call.
  Never call a blocking function directly from an `async def` route.
- **The periodic subsystems run on plain daemon threads** — the watch (one thread per watched kind
  plus a staleness watchdog) and the two periodic `*Loop` classes: stuck-env and tunnel
  reservations. Both share one shape: a `threading.Event`, a `_stop.wait(tick)` loop, a `_tick_once`
  that swallows and logs any exception so a bad pass can never kill the loop, and a
  directly-callable pass for deterministic tests. Both tick every minute.
- **The notification subscribers are `asyncio` tasks** on the lifespan's loop, one per running
  environment. They are the exception because they consume `httpx` streams; the watch thread pokes
  them through `loop.call_soon_threadsafe` rather than touching a task directly. **The SSH
  host-identity loop and the HTTPS certificate loop are tasks for the sibling reason** — the pass of
  each ends in a call on the shared async worker client — and hop their own blocking work (the share,
  the `step` subprocess, the making of a key) off the loop from inside the pass. **The timer loop is a
  task for the same reason**: every timer run drives headless sessions on that client, and each run is
  a task of its own, so a long turn never holds the tick. A prompt run is a task on the same loop, and
  so is each of its webhook deliveries. **The usage poll is a task too**: its one call per poll is on
  an async `httpx` client, and it reads the credential file off the loop.

## The bring-up executor

Asynchronous bring-up and teardown run on a shared `ThreadPoolExecutor` sized by
`BRINGUP_WORKERS = 4` (`context.py`), named `env-bringup`. Four is the whole concurrency budget for
provisioning: a fifth simultaneous create waits for a slot, which is why a lifecycle operation can
be accepted with a `202` and not start for a while. Nothing keys pool work to an env-id, so
serialising two jobs for one environment is the per-env gate's job, not the pool's
([gate.md](../lifecycle/gate.md)).

## Shutdown

**The mark is armed at the signal, not at the teardown.** uvicorn owns the SIGINT/SIGTERM handlers
for the whole of `Server.run` — it installs its own and restores the originals on the way out — so
`main.py` serves from an explicit `Config`/`Server` pair and overrides `handle_exit` instead of
calling `uvicorn.run`. The override sets the process's one-way **shutdown mark** (`shutdown.py`)
and then delegates. It has to be the signal: uvicorn emits the lifespan's shutdown event only
*after* its connection drain finishes, while the daemon threads above tick throughout that drain,
so a mark taken at teardown is late by exactly the window it exists to cover. Nothing disarms it,
and a fresh process starts unmarked, so the replacement controller's boot pass runs in full. The
[stuck-env pass](../lifecycle/stuck-env.md) is its one reader.

**The drain is bounded** — `GRACEFUL_SHUTDOWN_TIMEOUT = 10s` as uvicorn's
`timeout_graceful_shutdown`. The drain waits for every open connection to close, and the `GET
/stream` subscriptions the bot and vscode-desktop hold never do
([fleet-stream.md](../surfaces/fleet-stream.md)) — nothing closes them from this end — so an
unbounded drain leaves a signalled controller awake, watching a cluster it no longer serves, until
Kubernetes kills it. The bound cuts an in-flight stream rather than draining it, on every deploy;
both consumers re-read their state on connect, so nothing is lost. It must stay comfortably inside
the controller pod's termination grace — the chart sets none, so Kubernetes' 30s default — or the
kill outruns it and it buys nothing. Driving the server directly costs one thing `uvicorn.run` did
for free: a lifespan that failed to start returns normally with `Server.started` False, so `main`
exits `STARTUP_FAILURE` itself rather than letting the container report success.

The teardown is **not** a strict reverse of the sequence above, and does not need to be — the loops
and the watch stop by setting an event, which is non-blocking and order-independent. What the order
does guarantee is dependency: nothing that could still issue a request outlives the client it would
issue on.

The background upgrade roll is joined **first**, ahead of every other step: its `stop` → `start`
ops submit to the bring-up executor, which the lines below shut down. The watch stops next, then the
stuck-env and tunnel-reservation loops. The timer loop is stopped after them, cancelling its tick
and every run in flight, then the prompt runs, cancelling every run in flight and every webhook
delivery still pending ([prompt-runs.md](../timers/prompt-runs.md)). Both go early because a run
drives the worker clients the teardown closes, and a delivery the webhook client. The SSH
host-identity loop is cancelled next and the HTTPS certificate loop after it, both **ahead of the
notification subscribers**, because an in-flight pass holds the worker client the teardown goes on to
close. The notification subscribers are then cancelled and joined under a bounded
wait, and every worker-status entry left is evicted, which records the last activity of an env
still in use ([notifications.md](../surfaces/notifications.md#the-environments-last-activity)).
The bring-up executor is then shut down **without waiting**: a half-finished bring-up is recoverable on the next boot, and
blocking the pod's termination grace on one is not worth it. The usage poll is cancelled after it,
ahead of the client its call rides. Last, the seven async `httpx` clients are closed, followed by the
two synchronous ones — the tunnel-reclaim sidecar's, then the registry digest lookup's — which are
closed rather than awaited ([wiring.md](wiring.md)).
