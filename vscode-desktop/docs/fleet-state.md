# Holding the fleet live

How the model behind the environment and timers views is populated and kept current for as long as
the window is open. There is no refresh button because there is nothing for one to do.

## Subscribe, then fetch

The controller's `GET /stream` opens with **no snapshot** — clients fetch on connect — so every
attempt runs the same two steps in the same order:

1. dial the stream and start reading frames;
2. issue the client's own `GET /environments` and adopt the answer whole.

The order is load-bearing. Subscribing first is what makes the pair lossless: a change landing
between the two would be missed if the fetch went first. Frames that arrive **while the fetch is in
flight are queued** and applied after it, in arrival order — applying them underneath the fetch
would let its older snapshot win.

A fetch that fails makes the open connection useless, so the connection is dropped and the whole
sequence retried.

## What a frame does

`lib/fleet.ts` is the model: a map of environments keyed by env-id, a second map of their Claude Code
session sets, a third of every project's timers keyed by timer id, and six mutations.

| | |
| --- | --- |
| the fetch | replaces the map whole from the answer's `items` — it *is* the reconcile, so an environment `items` does not carry is one that left while the window was not listening — and drops the session sets and the timers with it, because the connection this seed belongs to re-sends every one of them. An environment the answer **withheld** is the exception, below |
| a `state` frame | replaces one environment whole |
| a `sessions` frame | replaces one environment's session set whole |
| a `gone` frame | removes one environment, session set and all |
| a `timer` frame | replaces one timer whole ([timers-view.md](timers-view.md)) |
| a `timer-gone` frame | removes one timer; one the store does not hold moves nothing |

Frames are unidentified, coalescing and never replayed, so there is no cursor to keep, nothing to
de-duplicate and no edit to track. A re-delivered `state` frame is a no-op because it carries the
environment whole. Every mutation re-renders the view from what the store holds; the row's own
identity is what keeps selection and expansion straight across that re-render
([environment-rows.md](environment-rows.md)).

Rows are listed in **natural label order** (`compareEnvironments`): a run of digits compares as the
number it spells, so `KubeCoder-2` comes before `KubeCoder-10`. Labels that compare equal — the
same label, or `env-01` beside `env-1` — are broken by env-id, which is unique, so the order is
total. Insertion order is arrival order, which is not an order at all — sorting is what keeps a row
where the operator last saw it. The view's two lists and the "Open Environment…" pick share the one
comparison ([environment-lists.md](environment-lists.md)).

Each change is announced with a discriminator (`seeded`, `cleared`, `state`, `sessions`, `gone`,
`timer`, `timer-gone`) and, where it concerns one environment or one timer, its id. What the
discriminator decides is which readings of the fleet move with it. The environment view re-renders
whole on every kind but the two timer ones, since no environment row is a function of a timer.
Capacity is a function of which environments hold a pod and the attachment probe of which transports
are up, and neither is a function of one environment's session set or of a timer, so a `sessions`,
`timer` or `timer-gone` change re-reads neither ([capacity-view.md](capacity-view.md),
[sessions.md](sessions.md)). The timers view moves on its own subset
([timers-view.md](timers-view.md)).

### A withheld environment keeps its row (D248)

The answer's other field is `unprojectable`: the env-ids whose record is present but did not project
on that call. `items` carries no state for them, so the seed reads their absence from it as a read
fault rather than a departure.

An id this window already holds a row for **keeps that row exactly as it stands, session set and
all** — the read fault costs it neither its place in the tree nor its children. The environment's
next `state` frame replaces the row whole, its next `sessions` frame the set, and its `gone` frame
removes both, exactly as for a row the fetch carried.

An id this window holds **no** row for is skipped rather than adopted: an id is not a projection and
there is nothing to draw a row from, so no placeholder row is drawn and no notice row either. A
window that started up during the fault stays one environment short until that environment's next
frame — and while the fault lasts there is none, because the controller withholds the environment
from both channels rather than announcing anything about it
([change-reconciler.md](../../controller/docs/surfaces/change-reconciler.md)).

The session set rides with the retained row because the ground the general drop stands on does not
hold for a withheld environment. The connection re-sends the sets out of the fleet hub's own map,
which a restarted controller fills by walking the projections `list()` returned
([fleet-stream.md](../../controller/docs/surfaces/fleet-stream.md)) — exactly what a read fault
takes the environment out of. So a controller that restarted during the fault re-sends the withheld
environment's set to nobody, and clearing it would leave the retained row's children blank with
nothing on the stream able to fill them.

## The parser

`lib/sse.ts` is the wire format and nothing else: chunks in, complete frames out. Both the `event:`
and `data:` fields cross the boundary, because the fleet stream is multi-kind and names each
frame's kind in `event:` — `applyFrame` takes `state`, `sessions`, `gone`, `timer` and `timer-gone`,
and drops every other kind before parsing — unlike the in-pod extension's reader
([open-session-events.md](../../vscode-extension/docs/open-session-events.md)), which consumes
single-kind channels and drops the field.

A `:`-prefixed line is the controller's keepalive: ignored, and a stream carrying nothing else is
healthy. `id:` is ignored — the state channel sets none, and the notification channel's cursor is
the controller's, keyed by client principal, never the client's own. Dispatch belongs to the blank
line, so a frame the connection cut in half is dropped with the connection; nothing resends it, and
the reconnect's own fetch is what recovers.

Frame kinds this version does not know are ignored rather than treated as errors.

## The reconnect loop

`lib/stream.ts` holds one connection for as long as the window holds a credential the controller
accepts, and reopens it with capped backoff whenever it drops: floor 500 ms, doubling, cap 10 s,
reset by every connection that opens. The cap is what a stale panel costs after a controller
restart, so it sits well short of the bot's — this is a window an operator is looking at.

Two rules beyond the backoff:

- **`200` alone is a stream.** Any other `2xx` is a named failure, not a connection.
- **A dial carries a 60 s inactivity timeout**, against the contract's 20 s keepalive, so a
  half-open socket becomes a reconnect rather than a panel that quietly stopped moving.

**A refused credential halts the session** rather than retrying it. The dial and the fetch both go
through the same authenticated path every other call takes, so a `401` has already put the panel
into its first-run state ([credential.md](credential.md)); re-dialling with a credential the
controller has turned down is noise. The way back is a new credential, which starts a new session —
and because a stored credential republishes the ready state, the hook stops the running session
before starting one, guarded by a generation counter so the old loop cannot carry on past it and
leave the window holding two connections.

## The connection indicator

One status-bar item, `kubecoderDesktop.connection`, on the left: `$(sync~spin) Connecting to
KubeCoder…`, shown **only** while connecting. `connecting` covers the first dial and every
reconnect, and holds until the seed fetch has landed — a panel with no rows in it yet is still
connecting as far as the operator is concerned. `idle` is a session that is not running, which is
every credential state but `ready` ([credential.md](credential.md)).

Nothing else is put in the status bar. Capacity has a view of its own
([capacity-view.md](capacity-view.md)) and deliberately does not appear here.

## Every window holds its own

Each open VS Code window runs its own extension host, so each holds its own connection and its own
copy of the fleet. Nothing is shared between windows.
