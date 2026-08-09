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

`collectViewerPids` in `extension.js` takes `vscode.window.terminals` and keeps the ones carrying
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
failed to launch. So `collect()` hands each panel's read over **unjoined** and `lib/viewers.js`
settles each on its own under the same `timeoutMs` as the HTTP leg. A panel that will not answer
drops out of the snapshot and is counted in the warning; the pids that did answer are still reported.
Joining them would turn one bad panel into total silence — which is exactly what the reaper reads as
"this window is gone", and would cost every other panel in it. Anything that is not a positive
integer is dropped the same way, and duplicates collapse.

## Failure is one warning per cause

The reporter never throws (EX-03/EX-08): the worker may not be serving yet, or may be an older build
that 404s the route. A refused connection, a non-204, a timeout, a failed panel read and a dropped
panel each name their cause on `console.warn` and leave the heartbeat running — and a cause that
**repeats** is not logged again until it changes, since those two conditions persist and would
otherwise cost twelve lines a minute for the life of the window. A clean report clears the memo, so a
cause that returns is named again.

`stop()` clears the timer and makes every later report a no-op. Reports are idempotent full snapshots,
so two in flight need no coalescing: the later claim re-stamps what the earlier one named.
