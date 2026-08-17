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

## `finished` means the controller has been told

The level flips when a `/status` response carrying the sequence's **final** status has been written —
not when the sequence ends. Two facts force that.

**`overall` cannot carry "the sequence is over."** It reduces to `succeeded` in every gap between one
step's outcome and the next step being appended, so the fact needs its own bit:
`setupstatus.Holder.Finish` stores the status and marks it terminal under one lock, `SnapshotFinal`
hands the reader both, and the advisory sequence's last publish is the one call to it (a cancelled
sequence returns earlier and never marks). The freshness poke still fires last inside the holder, so
the pull it provokes observes the flag as well as the status.

**The controller learns a setup status only by pulling for it.** It re-reads ③'s `GET /status` after
the worker's `status-changed` poke ([notifications.md](notifications.md)), so a level flipped at the
end of the sequence would let the consumer's single read beat the controller's own copy of the failure
and find nothing. That route is the controller's alone (D101/D182), which is what makes *serving* it
the honest moment: the handler calls `Hub.FinalStatusServed` only after `writeJSON` returned no error,
because a body that never reached the controller is not a status it could read. `writeJSON` returns
its encode error for that one caller and no other; every other route has nothing to do about a write
that failed mid-body.

`FinalStatusServed` is idempotent, so a controller pulling `/status` repeatedly announces the
transition once per worker.

What the flip orders the consumer behind is the **written response**, not the controller's caching of
it — a leg the worker cannot observe. That leg is one delivery already in flight, and a pull that
fails on it still evicts the cache entry, which is the residual this ordering does not cover.
