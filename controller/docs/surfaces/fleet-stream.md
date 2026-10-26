# The fleet-wide client stream (surface ①)

`GET /stream` — one subscription carrying the controller's projection of **every** environment, so a
fleet-wide client holds one connection however many envs exist and re-reads nothing. `FleetStreamHub`
(`fleet_stream.py`) is the fan-out; its environment frames come from the reconciler's chokepoint
([change-reconciler.md](change-reconciler.md)), its timer frames from the timer store's commits
([store.md](../timers/store.md)) and its usage frames from the usage poll ([usage.md](usage.md)), so
this surface observes nothing itself. The routes, payloads and status
codes are the contract's (`../../../docs/api/controller-api.md`, §`GET /stream`); this doc is the
mechanism behind them.

It sits **beside** the per-env [pushed environment state](env-state-stream.md) rather than replacing
it, and every dimension differs: this one is fleet-wide, opens with no environment, and is authorized
as a named client principal (`operator_only`, so an env-scoped self-action principal is refused before the
first byte); that one is per env, opens with a snapshot, and carries the `read` self-action. Merging
them would have bent the per-env stream to a shape only a fleet client needs.

Every frame rides one `event:`-tagged SSE stream, and the `: keepalive` interval is
`KEEPALIVE_SECONDS` **imported** from `env_state_stream` — one definition, because the two streams
sit behind one ingress and a drift between them would be a drift against one read timeout.

## Six channels, six policies

`state` and `gone` are the **state channel**: coalescing, unidentified, never replayed.
`notification` is the **notification channel**: ordered, identified, replayed. `enrollment` is the
**enrollment channel**: not env-keyed, coalescing by request id, and seeded on connect. `sessions` is
the **session channel**: env-keyed and coalescing like the state channel, but seeded like the
enrollment one. `timer` and `timer-gone` are the **timer channel**: keyed and coalescing by timer id,
and seeded on connect like the session channel. `usage` is the **usage channel**: one value rather
than one per key, latest-wins, and seeded on connect. They ride one
subscription because a client wants one connection, not because they behave alike — the policy split
is the point, and it is what keeps a snapshot a later fetch could recover from being paid for like a
fact no fetch can.

## The state channel: no snapshot on connect, and no event store (D024)

A subscriber that has just attached is sent **no environment**. The client's own `GET /environments`
is its reconcile, and there is no server-side event store, no `Last-Event-ID` and no resume: a client
that missed frames recovers from the last state it holds plus that fetch.

The connect sequence a client must run is therefore **subscribe, then fetch**. A change landing
between the two is not lost, because a state frame carries the whole `Environment` and is idempotent,
so a state frame and the fetch converge in either order.

**A departure does not have that symmetry.** A `gone` frame carries no state to re-apply, so a client
that lets a later-returning fetch land over it re-adds an env that no longer exists and holds that
tombstone until it reconnects. The order a client must hold is therefore: apply the fetch first, then
the frames that arrived while it was in flight. The bot's subscriber does exactly that — it reads no
frame until its seed has returned, so the frames queue on the open socket meanwhile
([fleet-subscription.md](../../../bot/docs/runtime/fleet-subscription.md)).

## Coalescing per env, latest-wins (D025)

A subscriber holds one pending value per env — `dict[env_id, Environment | None]`, `None` meaning
departed — not a queue. A client that stops draining is **caught up rather than backed up**, which
costs nothing because every frame is complete; an env that changed and then departed before a drain
is one `gone` frame. That is also what keeps `publish` cheap enough to run under the reconciler's
lock: one reference written per subscriber and a thread-safe wake, both O(1) and independent of
whether anyone is reading.

Coalescing is what makes the *client's* missed-change window real rather than an artifact: a status
that flips and reverses between two of a client's drains is one frame carrying the reverted value.
That is the accepted cost of deciding display at the client (D225,
[topology.md](../../../docs/architecture/topology.md)).

## The hub keeps its own change gate, and departures ride once

`_last` holds the projection last published per env. A projection the reconciler re-derives unchanged
rides no frame — the same whole-`Environment` comparison the per-env hub runs, seeded for every env
by `baseline()` before the socket opens. `_last_sessions` is the session channel's own gate, held
beside it and compared independently, which is what lets a Claude turn move the set and wake nobody's
env card. `_last_timers` is the timer channel's, keyed by timer id rather than env.

`forget` drops **both** entries and publishes the departure, so the second of the two vanish paths to
run for one teardown — the reconcile whose projection is gone, and the delete path — finds nothing
left to forget and the departure rides the wire once. Neither path reaches this hub on a read fault:
the reconcile arm confirms the record is off the share before forgetting anything
([change-reconciler.md](change-reconciler.md)). A departure for an env this hub never carried
is a silent no-op. It also drops any session set still parked in a subscriber's slot: a set drained
after the `gone` frame would describe an env the client has already dropped.

## The session channel (D233)

An environment's whole Claude Code session set, seeded on connect.

**D233 — the session set rides its own frame; it is not a field on the `Environment` projection.**
The set moves on every Claude turn where the projection does not, so carrying it on `state` would
re-render every subscriber's env card on a turn boundary. Two channels and two change gates instead:
an env's card still moves only when its projection does, and only the surfaces that show sessions
react to a turn. No field on `Environment` reports a session's liveness at all: whatever sessions an
env holds, their state reaches a subscriber here rather than on the projection.

The payload is `EnvironmentSessions` (`envId` + the same `SessionView` list
`GET /environments/{envId}/sessions` serves), published by the reconciler beside the projection and
under the same lock, from `reconcile` and `baseline` only. `publish_repaired` deliberately does not:
a poison-record repair moves no session set, and the startup baseline covers that env anyway.

- **Env-keyed, whole-set, coalescing latest-wins.** Its own slot per subscriber, which it cannot share
  with the state channel's: that map's two values *are* its two meanings — a projection to send,
  `None` for a departure — so an env holding a session set and a state change at once needs a slot per
  channel to hold both.
- **Unidentified and never replayed**, on the state channel's rule and for the same reason (D024).
- **Seeded on connect**, on the enrollment channel's. There is no fleet-wide session fetch for a
  client to reconcile against, so a subscriber that attached and saw no session frame could not tell
  "no sessions" from "not told yet". Unlike the enrollment seed this one is taken **under the
  registration lock** rather than read after it, because the sets live in this hub: seed and register
  are one atomic step, so a set published concurrently overwrites the seeded slot and goes out as one
  frame rather than a stale one followed by a fresh one.
- **An empty set is published, not withheld.** "This env has no sessions" is what a client draws its
  own emptiness from, and silence cannot say it — so every env carries a session frame from its first
  reconcile.

Within one drain pass the session frames follow the state frames, so a projection that pass carries
precedes the set that goes with it. That is a within-drain order and nothing more: on connect the
state channel opens with nothing while the session slots are full, so a fresh subscriber's first
session frames name envs no `state` frame has described — its own `GET /environments` is what
describes them.

## The timer channel

Every [timer](../timers/store.md) of every project, whole, whenever the timer store commits a change
to it, and a `timer-gone` carrying its id once it is deleted. Timers belong to projects, not to
environments, so the channel holds no env-keyed slot and a `gone` frame says nothing about them.

- **Fed the whole set on every commit.** `publish_timers` is the timer store's observer, called under
  the store's lock, so frames follow commit order and no write wires a publish of its own. The hub's
  `_last_timers` is the gate: a timer equal to what was last published rides no frame, and an id
  missing from the set is a deletion. The call only writes slots and wakes subscribers, so it never
  blocks the store's lock.
- **Its own slot per subscriber**, `dict[timer_id, Timer | None]`, read like the state channel's:
  a timer to send, `None` for a deletion. Coalescing is latest-wins per timer.
- **Unidentified and never replayed**, on the state channel's rule (D024).
- **Seeded on connect under the registration lock**, on the session channel's rule, so a timer
  published concurrently goes out as one frame, not two.
- **A deletion rides once and leaves the seed.** Dropping the id from `_last_timers` keeps it out of
  every later seed. A timer created and deleted before a subscriber drained reaches it as the
  `timer-gone` alone, which the contract tells a client to treat as nothing to do.

Within one drain pass the timer frames follow the state and session frames and precede the enrollment
and notification ones.

## The usage channel

The Claude subscription's usage reading, whole, whenever the [usage poll](usage.md)'s reading
changes. It is one fleet-wide value, so it is keyed by nothing.

- **The poll is its feed and its gate.** `UsagePoller` calls `publish_usage` with each reading that
  changed, so this hub keeps neither a gate nor a copy of the reading for the channel. The call
  writes one slot per subscriber and wakes it, the O(1) shape of `publish`.
- **One slot per subscriber**, `UsageReading | None`, latest-wins: a subscriber that stops draining
  is handed the newest reading, not each one it missed.
- **Unidentified and never replayed**, on the state channel's rule (D024).
- **Seeded on connect from the poll's own reading.** `current_usage` is a getter wired at
  composition, as `pending_enrollments` is — both roots assign it the poll's `reading`, a hub with
  nothing wired onto it seeds no usage frame, and a both-roots test pins the wiring. It is read under
  the registration lock, so it must neither block nor take that lock. Seeding from the poll rather
  than from the last published reading is what gives a connecting subscriber the latest `takenAt`,
  though a poll that moved only `takenAt` published nothing. The poll holds its reading before it
  publishes, with no `await` between, so a subscriber seeded with the older reading is already
  registered for the publish, and one connecting concurrently with it coalesces in its slot: one
  frame, not two.

Within one drain pass the usage frame goes **first**, ahead of the state frames, so on a composed
controller every subscriber's first frame is its usage seed.

## The notification channel: a bounded in-memory log

An agent's message to a human is the one fact no later fetch of the state recovers, so it is the one
thing this surface replays. `publish_notification` appends to a `deque(maxlen=NOTIFICATION_LOG_LIMIT)`
— 256 entries — and hands out monotonic ids from 1, **restarting with the process**. Subscribers get
no queue of their own: each holds a `cursor` and reads the shared log from it, so live delivery and
replay are one code path.

The log is in memory, and that is the accepted durability boundary: a **controller** restart loses
entries no client had been sent yet.

## The enrollment channel: seeded on connect, keyed by request id

A machine holding no credential posts an unauthenticated enrollment request, and the operator's
approve/deny prompt in Telegram is what answers it
([client-enrollment.md](../architecture/client-enrollment.md)). The announcement rides here because
surface ② is inverted — the controller has no callback path to the bot — so the request has to reach
it on the stream the bot already holds open.

**It is not env-keyed, and that is what shapes it.** An announcement is about a client and carries no
env-id, so it holds no slot in the per-env coalescing map. Each subscriber gets a slot dict of its
own keyed by **request id** instead, and `publish_enrollment` is the same O(1) shape as `publish`:
one slot write per subscriber and a thread-safe wake. It is called from the enrollment route's own
thread rather than the reconciler's, which needs no extra plumbing — the wake already crosses
threads.

**A connect is seeded, not replayed.** `pending_enrollments` — the still-parked set, wired at
composition because the pending set is built above this hub — is read **after** the subscriber is
registered, so a request parked in that window arrives through the slot *and* the snapshot under one
key, and goes out as **one** frame rather than two. That seed is the whole of the no-stranding
guarantee: a request is answerable only inside its TTL, so what a subscriber attaching is owed is
exactly what is still pending, and a bot that reconnects mid-window ends up able to answer a request
the operator would otherwise never see a prompt for. An approved, denied or expired request is not in
the seed — what is settled raises no second prompt. A hub with nothing wired onto it seeds nothing,
which is why both composition roots assign it and a both-roots parity test pins that they do.

**Every subscriber gets every announcement**, and only the bot acts on one; no per-client filtering
is built. What makes that acceptable is flat authorization: a subscriber is already an unrestricted
named client, so nothing on the frame grants it authority it lacks. It is not nothing, though — the
frame carries the request id, which is the one secret guarding the enrolling machine's unauthenticated
handoff, so a second subscriber written against this channel must treat an announcement as sensitive
rather than as a log line. No credential rides it: the mint happens on the approval, and the
credential goes to the asking machine's own poll. The frame carries no `id:` either — the position
this stream persists is the notification cursor's alone.

## The cursor is the controller's, keyed by the client principal

`NotificationCursorStore` (`notification_cursors.py`) persists one small file on the share —
`<zfs>/system/notification-cursors.json`, `{"cursors": {"<client>": <last-delivered id>}}` — beside
the repo MRU, the share's idiom for durable state too small for a database (D046/D061). A request
carries nothing that claims a position: `Last-Event-ID` is ignored and the key is
`ClientPrincipal.name`, which lives in the client's record rather than in the credential, so
re-issuing a client's credential leaves its position untouched.

**A connect is never refused over the cursor.** One expression covers all three degrade cases:

```python
cursor = last_id if persisted is None else min(persisted, last_id)
```

No usable position (absent file, garbage, a non-integer entry) and a position ahead of the log — the
normal state after a controller restart, since the log resets and the share does not — both land on
the head, where nothing already logged is owed.

The read tells an **absent** file from one it could not read into a cursor map, even though both
degrade the same way: absent is a share nobody has been delivered from yet and stays silent, while a
file that is there and yields no map logs at `error`. The fault is fleet-wide — one file holds every
client — so each reconnecting client replays from the head, and the next `record` writes the map it
read as empty, plus its own position, over whatever the file held. A cursor that has fallen off the bounded log's back
stays where it is, so the drain hands over whatever the bound left.

**The position advances before the frames go out.** A client that dies mid-flight loses that entry
rather than being handed it twice on reconnect, which is what *delivered exactly once* means here.
Both the read and the write are off-loop (`asyncio.to_thread`), and one lock covers the store's
read-modify-write, because the file holds every client's position and two clients advancing at once
would otherwise lose one of the two updates.

One consequence to know before pointing a second client at an existing credential: two live
subscriptions under **one** client name share that persisted position, so whichever writes last is
where the next connect resumes.
