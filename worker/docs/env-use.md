# The environment's use

`envuse.Monitor` (`internal/envuse/monitor.go`) is the worker's account of whether the environment is
in use, which `/status` carries as `activity`
([worker-api.md](../../docs/api/worker-api.md#get-status--detail)). What that value means north of
the worker, and why it is drawn where it is, is
[env-activity.md](../../docs/architecture/env-activity.md) (D287).

## Three halves, one sample

`envuse.New(window, ssh, turns...)` takes each half behind a small interface, wired in `main.go`:

- **The window** — `session.ViewerPresence.LastReport`: when the last viewer report arrived from any
  window, and whether one did within `ViewerGrace` (30 s). Every report stamps it, an empty or
  garbled one included, since a window with no session panel open is still connected; a report
  carries no window identity, so any one window holds the environment in use. The extension posts
  only while its window has answered a round trip within the last 3 minutes, so the silence is the
  window's
  ([viewer-presence.md](../../vscode-extension/docs/viewer-presence.md#the-window-answers-first)).
- **SSH** — `capability.Sshd.OpenSessions`, the authenticated SSH and SFTP sessions the supervised
  daemon holds ([capabilities/sshd.md](capabilities/sshd.md#open-sessions)).
- **Turns** — the headless engine and the interactive manager, each a `TurnInFlight` and a
  `LastMessage`. A headless session is in flight while `busy` or `interrupting`, and its messages are
  its own clock, the idle clock every request to it resets
  ([sessions/headless-engine.md](sessions/headless-engine.md#the-1-hour-idle-reaper)). An interactive
  session is in flight while its newest Claude status file reads mid-turn and its tmux is alive
  ([sessions/working.md](sessions/working.md#mid-turn-the-environments-narrower-verdict)), and its
  messages are D164's transcript derivation with no fallback — never the registry's stored
  `lastActivityAt`, which a restore seeds ([sessions/last-activity.md](sessions/last-activity.md)). A
  row under a nudge exclusion is never in flight and answers with the use the exclusion recorded
  ([sessions/restore-nudge.md](sessions/restore-nudge.md#a-background-shell-nudge-is-not-use)).

`Run` samples every `Interval` (5 s) on the shared background context: in use is a connected window,
an open SSH session or a turn in flight. The SSH count is taken on every sample, so the last instant
a session was open stays current; the turns are asked only when neither presence holds, the
in-memory engine before the manager's file reads, and tmux only about a row whose status claims a
turn.

## A poke per flip, never per heartbeat

A sample pokes `status-changed` only when the verdict flips
([api/notifications.md](api/notifications.md)), so a window's 5 s heartbeat costs the controller
nothing. sshd's authentication line calls `Login`, which stamps the SSH instant and pokes when the
environment is out of use: a session that opens and closes between two samples still reaches the
controller. While something else holds the environment in use a login owes no poke, because leaving
use pokes.

`/status` serves the last sample rather than a fresh verdict. A per-read verdict would leave the
sample comparing only against itself, and a short SSH session would read in use with no poke to clear
it. A read moves nothing it reports, save that it ends a nudge exclusion the transcript shows a turn
past.

## What `lastUsedAt` holds

The newest of the last window report, the last instant a sample or a login saw an SSH session open —
the session's end, to within a sample — and the newest session message, reported whether or not the
environment is in use now. It is **process memory**: a fresh pod holds no window or SSH history, and
an ended or reaped session takes its messages with it, so the value can move back. The controller
keeps its own forward-only maximum
([notifications.md](../../controller/docs/surfaces/notifications.md#the-environments-last-activity)).
