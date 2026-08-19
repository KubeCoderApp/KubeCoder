# The advisory setup-progress level

`setupprogress.Hub` is the cell behind `GET /local/setup/events`, the localhost channel that tells an
in-pod client whether this pod's [advisory setup sequence](../setup/advisory.md) is still running.
The route, its framing and the bind it sits on are in
[localhost-subpath.md](localhost-subpath.md); this doc is the two properties that decide what it
means.

## It publishes a level, not an event

`Subscribe` returns the current phase **and** the subscriber's channel under one lock, so the handler
writes that phase as the first frame of every connection and the transition arrives as a second frame
at most once. Nothing sequences a client's start against the setup goroutines
([../startup-and-lifecycle.md](../startup-and-lifecycle.md)), so connecting after the transition is
the ordinary case rather than an edge one — an edge-only channel would lose that race, and lose it for
a consumer that takes exactly one controller read and never retries. A reconnect re-delivers the level
for the same reason: making *that* harmless is the consumer's job, not the hub's
([the extension's one-shot](../../../vscode-extension/docs/environment-warnings.md)).

The hub sits on the same lifecycle as `notify.Hub` and `opensession.Hub` — buffered per-subscriber
channels, a mutex-guarded registry, a once-closed shutdown broadcast — and is a **third typed
instance** of it, so a `Phase` can no more reach an open-session subscriber than an open-session signal
can reach a `/notifications` one ([notifications.md](notifications.md)). A per-subscriber buffer of
**one** is lossless here, one value being all a subscriber can ever receive.

Nothing is durable. The level lives in the worker process, starts at `running` in every fresh pod, and
a sequence cut short by shutdown never moves it off `running`.

## `finished` means the controller is holding the final status (D213)

The level flips when the controller **acknowledges holding** the sequence's final status, on
surface-③ `POST /setup/final-ack` — not when the sequence ends, and not when the worker wrote a
`/status` response carrying it. Three facts force that.

**`overall` cannot carry "the sequence is over."** It reduces to `succeeded` in every gap between one
step's outcome and the next step being appended, so the fact needs its own bit:
`setupstatus.Holder.Finish` stores the status and marks it terminal under one lock, `SnapshotFinal`
hands the reader both, and the advisory sequence's last publish is the one call to it (a cancelled
sequence returns earlier and never marks). The freshness poke still fires last inside the holder, so
the pull it provokes observes the flag as well as the status. `GET /status` then serves both halves —
the status as `setup`, the mark as the required `setupFinal` — and flips nothing itself.

**The controller learns a setup status only by pulling for it.** It re-reads ③'s `GET /status` after
the worker's `status-changed` poke ([notifications.md](notifications.md)), so a level flipped at the
end of the sequence would let the consumer's single read beat the controller's own copy of the failure
and find nothing.

**A written response is no evidence the controller kept it.** That pull is fail-closed: a transport
error, a timeout, a wrong-shape body or a non-JSON 2xx evicts the cache entry
([the controller's half](../../../controller/docs/surfaces/notifications.md)), so bytes that reached
the socket can still leave the controller with nothing to answer the consumer's read with. The
acknowledgement is the evidence: the controller sends it only after caching the status, and the route
it lands on is the one caller of `Hub.FinalStatusServed`. Like `GET /status`, that route is the
controller's alone — the per-env bearer, never the localhost mux (D101/D182) — which is what keeps an
in-pod client from flipping the level for itself.

The ordering **self-heals**: an acknowledgement that never arrives leaves the level `running`, and the
controller acknowledges again on every later pull of a final status. `FinalStatusServed` is
idempotent, so the transition is still announced exactly once per worker.
