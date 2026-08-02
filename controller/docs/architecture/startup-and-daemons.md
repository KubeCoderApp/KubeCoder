# Startup, shutdown and the daemon loops

The FastAPI lifespan brings seven subsystems up in a fixed order, then tears them down. The order is
load-bearing — several steps read the live pod cache and would silently do nothing against a cold
one — so this doc is its single home; the docs for the individual subsystems describe what each pass
*does* and link here for where it sits. What gets *built* (and by whom) is
[wiring.md](wiring.md).

## The startup sequence

Each step below runs inside `create_app`'s `lifespan`, in this order.

1. **The event emitter** starts first, before anything that could emit, so the watch's baseline and
   the first transitions have somewhere to go ([events.md](../surfaces/events.md)).
2. **The watch** starts and warms the env cache — a blocking initial list, so it runs off-thread.
   Everything after this point may assume the cache reflects the cluster
   ([watch.md](../state/watch.md)).
3. **The tunnel-reservation reaper** runs a one-shot pass, then its loop starts. It runs *before*
   recovery on purpose: recovery's orphan-folder sweep removes a metadata-less env remnant past its
   grace, and a reservation file inside such a remnant must be reclaimed before that removal deletes
   the only copy of its tunnel identity. The pass is disk-only, so it needs nothing warmed
   ([tunnel-reservations.md](../lifecycle/tunnel-reservations.md)).
4. **The recovery kick** runs a one-shot pass, then its loop starts. It *must* run after the watch
   warms: a pre-warm pass reads every environment as pod-less and would mass-error healthy running
   ones ([recovery.md](../lifecycle/recovery.md)).
5. **The shared-repo GC** runs a one-shot due-check pass, then its loop starts. After the watch, so
   the share is mounted; the due-based marker makes the kick a no-op for any clone collected within
   the week ([shared-repos.md](../state/shared-repos.md)).
6. **The notification subscribers** start last of the awaited steps. The cache is warm, so the
   running set is derivable, and this call actively dials every already-running env's worker SSE
   stream ([notifications.md](../surfaces/notifications.md)).
7. **The upgrade roll** is **spawned, not awaited** (D156). It is the one startup pass whose cost
   is O(fleet), and uvicorn creates the listening socket only after this half of the lifespan
   *returns* — so awaiting it here would hold `:8080` closed for the whole roll, with every probe
   getting connection-refused rather than a `503`. Nothing is awaited after the spawn, so the pass
   cannot begin until the socket is open ([upgrade-roll.md](../lifecycle/upgrade-roll.md)).

Two correctness predecessors are what keep the roll after steps 2 and 4 rather than at the top of
the lifespan. Run before the watch, it reads every env pod-less and rolls **nothing** — the exact
miss it exists to prevent. Run before the recovery kick, recovery would judge "stuck" against a
post-roll world. The two passes act on disjoint sets either way: a teardown recovery resumes runs on
an `op=delete` env, which the roll's gate 2 declines. Its position relative to the notification
subscribers carries nothing: that set converges through `on_env_changed`.

Steps 2–5 are blocking cluster and disk work and all run through `anyio.to_thread.run_sync`, so a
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
- **The periodic subsystems run on plain daemon threads** — the event emitter, the watch (one thread
  per watched kind plus a staleness watchdog), and the three periodic `*Loop` classes — recovery,
  tunnel reservations, shared-repo GC. Those three share one shape: a
  `threading.Event`, a `_stop.wait(tick)` loop, a `_tick_once` that swallows and logs any exception
  so a bad pass can never kill the loop, and a directly-callable pass for deterministic tests. The
  ticks are a minute for recovery and the tunnel reaper, a day for the shared-repo GC.
- **The notification subscribers are `asyncio` tasks** on the lifespan's loop, one per running
  environment. They are the exception because they consume `httpx` streams; the watch thread pokes
  them through `loop.call_soon_threadsafe` rather than touching a task directly.

## The bring-up executor

Asynchronous bring-up and teardown run on a shared `ThreadPoolExecutor` sized by
`BRINGUP_WORKERS = 4` (`context.py`), named `env-bringup`. Four is the whole concurrency budget for
provisioning: a fifth simultaneous create waits for a slot, which is why a lifecycle operation can
be accepted with a `202` and not start for a while. Nothing keys pool work to an env-id, so
serialising two jobs for one environment is the per-env gate's job, not the pool's
([gate.md](../lifecycle/gate.md)).

## Shutdown

The teardown is **not** a strict reverse of the sequence above, and does not need to be — the loops
and the watch stop by setting an event, which is non-blocking and order-independent. What the order
does guarantee is dependency: nothing that could still issue a request outlives the client it would
issue on.

The background upgrade roll is joined **first**, ahead of every other step: its `stop` → `start`
ops submit to the bring-up executor and emit through the emitter, both of which the lines below shut
down. The watch stops next, then the recovery, tunnel-reservation and shared-repo-GC loops. The
notification subscribers are then cancelled and joined under a bounded wait. The emitter stops next
— after every producer, so a final envelope still drains — by queueing a sentinel and joining its
thread for up to its post timeout. The bring-up executor is then shut down **without waiting**: a
half-finished bring-up is recoverable on the next boot, and blocking the pod's termination grace on
one is not worth it. Last, the five async `httpx` clients are closed, followed by the
tunnel-reclaim sidecar's synchronous client, which is closed rather than awaited
([wiring.md](wiring.md)).
