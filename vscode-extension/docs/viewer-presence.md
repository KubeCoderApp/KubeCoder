# Reporting this window's session viewers

The worker cannot tell a live session panel from a `tmux attach` whose window went away — so this
window says so, continuously. `lib/viewers.ts` POSTs the tmux client pids of the session panels open
in this window to the worker's localhost surface (`POST http://127.0.0.1:44556/local/viewers`, D071,
no credential), and **the silence when it stops is the signal**: the reaper on the other side detaches
a client that was claimed and then went unclaimed past its grace window
([worker/docs/sessions/phantom-attach-reaper.md](../../worker/docs/sessions/phantom-attach-reaper.md)).
There is no goodbye to send, and a failed report is not worth retrying: the next heartbeat is one
interval away and the grace window is six of them. The extension host outlives its window, though, so
the silence has to be made: every report asks the window first, and claims only while the window
has answered within the last 3 minutes ([below](#the-window-answers-first)).

`startViewerReporter({host, port, path, timeoutMs, collect, probe})` returns `{report, stop}`.
`extension.ts` starts it beside the SSE consumer, fires `report()` from `onDidOpenTerminal` and
`onDidCloseTerminal`, and stops it from both the subscription disposable and `deactivate`, the
consumer's belt-and-braces shape. The **5 s heartbeat has one home**, `DEFAULT_INTERVAL_MS` in
`lib/viewers.ts`, as do the probe's deadline and the answer horizon below; `extension.ts` passes
none of the three, and tests inject them through the options. The first report goes out
immediately rather than one interval late.

## The window answers first

VS Code keeps a remote extension host running through its reconnection grace — 3 h, or 5 min once
another window connects to the same server — and its timers with it. A window closed uncleanly, a
laptop in standby or a dropped network leaves this extension beating on: in a live test (2026-10-08,
Remote-SSH, the client machine killed) it went on reporting for the 18+ minutes watched, and the
panel's tmux client stayed claimed. Nor can the host see the window go. No API exposes the
connection, `vscode.window.state` is a host-side cache, and a call the host makes to a window that is
away is queued, resent on reconnect and never rejected.

So every report asks the window first — the heartbeat's and the panel open/close events' alike.
`extension.ts` hands `startViewerReporter` a `probe`: a `setContext` of the private key
`kubecoder.windowProbe`, which the renderer executes and answers. Its payload is a few bytes, and it
sets the same value every time, so the workbench shows no change. `windowProbe` in `lib/viewers.ts`
races it against `DEFAULT_PROBE_TIMEOUT_MS`, 8 s: well above the 3 s after which VS Code's RPC layer
counts a peer unresponsive, and under the worker's 30 s grace window.

**The window counts as connected while it has answered within the last 3 minutes**
(`DEFAULT_ANSWER_HORIZON_MS`). Once the report stops waiting, it collects its panels and posts if
its own call answered in time or the window's last answer falls within the horizon; otherwise it
posts nothing and collects no panels. The horizon is that long because a window left in the
background for more than 5 minutes is throttled: Chromium wakes it about once a minute, for a few
seconds, and it answers only then. Gated on each report's own answer, such a window would go quiet
for most of every minute and the worker would reap the panels of a window the operator had merely
not been looking at; 3 minutes outlasts two missed wake-ups.

- **At most one probe is outstanding.** A report that finds a call in flight waits on that call's
  answer, up to the call's own deadline, so a panel opened beside a heartbeat is still claimed at
  once. A report that finds the call past its deadline stops waiting at once and claims on the
  horizon alone. Hours away cost one queued call, not one per heartbeat. A report that sends a fresh
  call to a hidden window waits out the deadline before it claims, so a throttled window's claims
  are at most a heartbeat plus the deadline apart, well inside the worker's grace.
- **Any answer is the window answering.** An answer that lands after its deadline settles no report,
  but it refreshes the horizon all the same: under throttling that is the common case — the queued
  call answered at the window's wake-up — and so is the replay on reconnect. A rejection, or a probe
  call that throws, is not an answer and refreshes nothing.
- **The first report needs a real answer.** Until the window has answered once there is nothing to
  lean on: a window that has never answered posts nothing.
- **Inside the horizon the probe warns nothing.** A report whose own call went unanswered, or was
  rejected, still claims. Past the horizon the report's own cause is warned, once.

The silence therefore begins once the window has gone 3 minutes without answering, and the reaper
detaches its panels once the worker's grace window has passed after that. A standby, a killed client
machine or a dropped network closes the open session panels as a closed window does, about 3
minutes plus the grace after the window's last answer; reopening them is by hand, and the sessions
are untouched ([the accepted cost](../../worker/docs/sessions/phantom-attach-reaper.md#the-costs-all-accepted)).
A cleanly closed window is not held by the horizon: `deactivate` stops the reporter at once.

## What is claimed

`collectViewerPanels` in `extension.ts` takes `vscode.window.terminals` and keeps the ones carrying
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
  clears nothing; the claims it does not name simply age out. It is still the window's heartbeat:
  the worker counts the environment in use while any report arrives within its grace window, so a
  window with no session panel open counts too
  ([worker/docs/env-use.md](../../worker/docs/env-use.md)).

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
`Terminal` object itself) and a `read()` handing over its pid thenable. `lib/viewers.ts` holds one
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
that 404s the route. A refused connection, a non-204, a timeout, a window probe unanswered or failed
past the horizon, a failed panel read and a dropped panel each name their cause on `console.warn` and leave the
heartbeat running — and a cause that **repeats** is not logged again until it changes, since those
conditions persist (a window away for hours is named once) and would otherwise cost twelve lines a
minute for the life of the window. A clean report clears the memo, so a cause that returns is named
again.

`stop()` clears the timer and makes every later report a no-op; a report already in flight still
settles but names no cause. Reports are idempotent full snapshots,
so two in flight need no coalescing: the later claim re-stamps what the earlier one named.
