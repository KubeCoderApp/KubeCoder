# The phantom-attach reaper (D202)

A VS Code panel showing a session is a `tmux attach` client, and the window's `ptyHost` keeps that
process running when the connection behind it drops: no reload, no exit, nothing tmux can observe. So
`tmux list-clients` keeps reporting the client attached indefinitely — `kc session status` says
`Connected`, the Reconnect tab's hide-already-attached filter hides the session, and a bare
`kc session` in that cwd creates a duplicate instead of reconnecting
([connect-cli.md](connect-cli.md)).

The worker cannot tell a live viewer from an orphan by looking at it. So it doesn't look: **a
connected VS Code window claims the clients it is showing, continuously, and silence is the signal**.
The claim channel is `POST /local/viewers` ([../api/localhost-subpath.md](../api/localhost-subpath.md));
the window half is
[vscode-extension/docs/viewer-presence.md](../../../vscode-extension/docs/viewer-presence.md).

**The silence is the window's, not the extension host's.** VS Code keeps a remote extension host
running through its reconnection grace — 3 h, or 5 min once another window connects — so the
extension's heartbeat outlives a window closed uncleanly, a standby or a dropped network. Observed
live on 2026-10-08: with a Remote-SSH window's client machine killed, its extension host went on
reporting for the 18+ minutes watched, and the panel's client stayed claimed. What makes the silence
is the extension's **window probe**, a round trip through VS Code's own extension-host→renderer
channel: **a window counts as connected while it has answered the probe within the last 3
minutes**, and the extension goes on claiming its panels for as long as it does
([viewer-presence.md](../../../vscode-extension/docs/viewer-presence.md#the-window-answers-first)).
A window left in the background is throttled — Chromium wakes it about once a minute and it answers
only then — so a throttled background window keeps its panels, and the silence that leads to a reap
begins once the window has gone 3 minutes without answering. This side reads claims and their age,
and nothing else.

## The claim table

`session.ViewerPresence` (`internal/session/presence.go`) records, per tmux client PID, when a window
last named it. Its clock is an injected `now` field — the manager's idiom — so the grace window is
asserted exactly rather than slept through.

- **A report is one window's full snapshot of its own panels**, and windows report independently, so
  claims **union**: a PID any window names is claimed, and a closing panel simply stops being named.
  An empty snapshot adopts nothing, refreshes nothing and clears nothing — a window can only ever add
  to the union, never speak for another's panels.
- **Membership is adoption.** There is no separate flag: a PID enters the table only by being claimed,
  so a client no window ever named — the extension absent or outdated, a hand-run `kc session attach`
  in an ordinary VS Code terminal, a `kubectl exec` shell — can never be named by the read below.
- **A claim must not outlive the client it named.** PIDs are recycled, so `Retain(live)` drops every
  claim whose PID is not in the current client set. The bound is the tick that *sees* the exit, not
  the exit: a PID recycled ahead of that tick inherits the departed claim, which a protocol of bare
  PIDs cannot close and where the whole cost is one detach.
- `Unclaimed()` returns the adopted PIDs, ascending, silent for at least `ViewerGrace`. It names
  candidates only; the fence and the detach are the reaper's, and it is the read's only caller.
- **Every report is also a heartbeat.** `Claim` stamps the report's arrival whatever it names, and
  `LastReport` answers with that instant and whether it falls within `ViewerGrace`: the window
  presence the environment's use reads ([../env-use.md](../env-use.md)). An empty snapshot, which
  touches no claim, still stamps it.

## The reap rule

`session.Reaper` (`internal/session/reaper.go`) ticks every `ViewerReapInterval` on the shared
background context, off the same `ViewerPresence` instance the route writes. A client is detached only
when **all three** hold:

1. it is a **ptyHost descendant** — the jurisdiction fence;
2. it was **adopted** — some window claimed it at least once;
3. it has been **unclaimed for at least `ViewerGrace`**.

One tick, in this order — and the order is load-bearing: short-circuit while the table is empty;
`tmux list-clients`; `Retain` over the live PIDs (so no claim outlives its client before anything is
judged silent); `Unclaimed()`; classify those candidates; detach the intersection by client name
(`tmux detach-client -t <client_name>`).

The client query here is deliberately **not** `AttachedTmuxSessions`. That one answers a hide filter
and degrades to an empty set on any error ("on doubt, show them all"); this one carries per-client
rows and **propagates** the error, because a reaper must detach nothing at all when it cannot see the
client set rather than read a failure as "nothing is attached". A blind tick is silent: it is a 5 s
background loop, and a broken tmux is already loud everywhere else.

Because the scan runs only once a candidate exists, the steady-state cost is one `tmux list-clients`
per tick — and nothing at all while no window has ever reported, which is what makes the worker half
shippable ahead of the extension.

### The jurisdiction fence

Only terminals a VS Code window put on the screen may ever be detached. The worker cannot measure
liveness for a client it did not parent, and detaching a `kubectl exec` or a plain `ssh` shell's own
`tmux attach` would kick the operator out of a live shell.

The fence is **descent from a `ptyHost`** — a process carrying `--type=ptyHost` as a whole argv
element, matched from a `/proc` snapshot read live per tick (`internal/session/procancestry.go`).
That is the process which directly parents a window's `tmux attach` clients, and matching on it is
what makes the fence indifferent to how the window got in: a tunnel window's server sits several
levels below `code tunnel` (`tini → worker → code tunnel → sh → node server → ptyHost → the
client`), a Remote-SSH window's under the sshd session instead, and both put a `ptyHost` directly
above the client. Descent from the tunnel itself would both admit every exec shell the tunnel spawns
and miss the Remote-SSH window entirely, so the tunnel is not the fence. Several ptyHosts may be
running — a second VS Code server, or one left from a previous connection — and descent from any of
them is inside it.

It **fails closed**: no ptyHost found, or a `/proc` that cannot be read, puts nothing in jurisdiction.
The scan is never cached, because a server's pid moves across a reconnect — the tunnel's across a
`Stop()`/`Start()` cycle — and the parent-chain walk is hop-bounded — a snapshot of a live process table can hold a recycled-pid cycle,
and a daemon loop must not be able to spin on one.

## The costs, all accepted

**A reap disposes the VS Code panel behind the client.** The detach makes `tmux attach` exit, and that
process *is* the panel
([vscode-extension/docs/panel-lifecycle.md](../../../vscode-extension/docs/panel-lifecycle.md)), so
a window that goes away costs its open panels and reopening them is a manual act: a closed window,
a standby, a killed client machine and a dropped network alike. What is lost is the tab, not the
work: a detach leaves the tmux session, the agent and the scrollback untouched, so reopening the
session returns the operator to it.

**Detection is late by the horizon.** A standby, a killed client machine or an unclean close keeps
the window's claims alive until it has gone 3 minutes without answering, so its session goes on
reporting `Connected` — and a bare `kc session` in its cwd goes on duplicating — for about 3 minutes
plus `ViewerGrace` after the window's last answer. That is the price of a throttled background
window keeping its panels: one that answers once a minute is still there. The horizon is sized to
that wake-up, not to protect the panel of a window that is gone — past it, holding the panel only
delays the reconnect this exists to fix, so there is no resurrect path.

**A ghost from a force-killed `kubectl exec` or plain `ssh` shell is out of jurisdiction by
construction**,
so it stays attached until the pod is recycled and bare `kc session` in that cwd still duplicates.
Clearing it by hand is the operator's move. That is the fence working, not a gap in it.

## The parameters

`ViewerGrace` is **30 s** and `ViewerReapInterval` is **5 s**, both fixed constants beside the code
that reads them, matching the extension's 5 s reporting heartbeat: six missed reports before a reap,
well past any GC pause or event-loop stall. A session stops falsely reporting `Connected` within
`ViewerGrace` plus one tick of the window's last report, which the extension sends up to its 3-minute
horizon after the window's last answer. They are deliberately **not** config keys — nothing here
needs per-env tuning, and a config key costs a manual page — and neither is the horizon, a constant
of the extension's.

There is **no** cross-check against the tunnel's own idea of connectedness. The base rule stands
alone: parsing `code tunnel` output is fragile and adds a second signal that can itself be wrong,
while a wrongly reaped client is only *detached* — the session and the agent survive and the operator
reopens the panel.
