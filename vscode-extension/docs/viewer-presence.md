# Reporting this window's session viewers

The worker cannot tell a live session panel from a `tmux attach` whose window went away — so this
window says so, continuously. `lib/viewers.js` POSTs the tmux client pids of the session panels open
in this window to the worker's localhost surface (`POST http://127.0.0.1:44556/local/viewers`, D071,
no credential), and **the silence when it stops is the signal**: the reaper on the other side detaches
a client that was claimed and then went unclaimed past its grace window
([worker/docs/sessions/phantom-attach-reaper.md](../../worker/docs/sessions/phantom-attach-reaper.md)).
There is no goodbye to send — a closing tab, a sleeping laptop and a dropped network all stop the
extension host the same way — and a failed report is not worth retrying: the next heartbeat is one
interval away and the grace window is six of them.

`startViewerReporter({host, port, path, timeoutMs, collect})` returns `{report, stop}`.
`extension.js` starts it beside the SSE consumer, fires `report()` from `onDidOpenTerminal` and
`onDidCloseTerminal`, and stops it from both the subscription disposable and `deactivate`, the
consumer's belt-and-braces shape. The **5 s heartbeat has one home**, `DEFAULT_INTERVAL_MS` in
`lib/viewers.js`; `extension.js` passes no interval. The first report goes out immediately rather
than one interval late.

## What is claimed

`collectViewerPanels` in `extension.js` takes `vscode.window.terminals` and keeps the ones carrying
**either injected identity** — the session name or the launch id
([panel-lifecycle.md](panel-lifecycle.md), [launch-id-channel.md](launch-id-channel.md)). Both kinds
of panel this extension opens become tmux clients, and a client no window ever claims is one the
reaper never heals, so keying on the session-name marker alone would strand every *Start Claude
Session* panel. A terminal this extension did not create carries neither and drops out.

The pid is `Terminal.processId`: the panel's process is `kc session attach`, which execs into
`tmux attach` without forking, so the pid the host reports **is** the tmux client's.

Two consequences worth holding on to:

- **The heartbeat, not the open event, is what adopts a panel.** A launched panel whose picker is
  still up is not a tmux client yet; the worker prunes a claim naming a pid no client holds, so a
  reporter that fired on open alone would leave that panel unadopted. Reporting the pid early costs
  nothing — the worker matches every report against tmux, which is authoritative.
- **An empty snapshot is still posted.** Claims union in the worker, so a report naming nothing
  clears nothing; the claims it does not name simply age out.

## One panel cannot silence the window

`Terminal.processId` is host-owned and may reject, or never settle at all, for a panel whose process
failed to launch. So `collect()` hands each panel's read over **unjoined** and every report waits on
each of them separately, under the same `timeoutMs` as the HTTP leg. A panel that will not answer
drops out of that snapshot and is counted in the warning; the pids that did answer are still reported.
Joining them would turn one bad panel into total silence — which is exactly what the reaper reads as
"this window is gone", and would cost every other panel in it. Anything that is not a positive
integer is dropped the same way, and duplicates collapse.

Giving up is **per report, not per panel**: the read is left running, and a pid that arrives after
one report's bound is claimed by the next. A panel no report ever claims is a phantom the reaper
detaches, which is the worse of the two faults.

## Each panel is read once

`collect()` yields one entry per open panel — a **key** identifying that panel across reports (the
`Terminal` object itself) and a `read()` handing over its pid thenable. `lib/viewers.js` holds one
memoized record per key, rebuilt from every `collect()`, so a panel that closed drops out of it with
its read. `read()` runs on the first report that names the panel and never again; later reports take
the answer off the record, and a record that has settled hands it back with no promise at all.

A reaction attached to a thenable that never settles is held by that thenable for as long as it
lives, and the host owns this one — nothing on this side can detach it. Subscribing per report would
grow what the host retains with the window's **uptime**, at the heartbeat's rate; reading once bounds
it by the panels the window has open, which is what an editor left running for weeks needs. So the
per-report bound sits on the record rather than on the host's thenable: an unsettled record hands
each report a promise backed by a timer plus a waiter it drops on either exit, so a panel that will
not answer costs one subscription per report *in flight* rather than one per report ever made.

The key has to be stable across reports, or every report reads afresh and nothing is bounded. And
reading once is faithful to the API only because a session panel is transient and **is** its own
process ([panel-lifecycle.md](panel-lifecycle.md)): its `Terminal.processId` is one thenable settling
once, so a second read could tell this window nothing new.

## Failure is one warning per cause

The reporter never throws (EX-03/EX-08): the worker may not be serving yet, or may be an older build
that 404s the route. A refused connection, a non-204, a timeout, a failed panel read and a dropped
panel each name their cause on `console.warn` and leave the heartbeat running — and a cause that
**repeats** is not logged again until it changes, since those two conditions persist and would
otherwise cost twelve lines a minute for the life of the window. A clean report clears the memo, so a
cause that returns is named again.

`stop()` clears the timer and makes every later report a no-op. Reports are idempotent full snapshots,
so two in flight need no coalescing: the later claim re-stamps what the earlier one named.
