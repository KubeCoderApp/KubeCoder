# Open Files over SMB

The folder button on an environment row, the URL each platform hands its own file manager, and
the check that goes in front of the Windows one. The row's other verbs are
[row-actions.md](row-actions.md).

The folder button is on a row under three gates, the same three the bot's card runs for its SMB
line: the deployment composes the Samba sidecar, the environment is `running`, and it is reached at a
host, `endpoints.host`, which is its DNS name or its IP address.

The share is fixed at `/work` and carries no username — the share is authenticated and the client
prompts for the account, so baking one in only makes the path wrong for everyone else. Both
platforms hand a URL to the desktop's own external opener; what differs is the form of the path,
and whether anything runs before the open:

| Platform | The URL the opener takes | Before the open |
| --- | --- | --- |
| Windows | `file://<host>/work`, which *is* the UNC path `\\<host>\work` | the share is checked — a check that did not reach it opens nothing |
| everything else | `smb://<host>/work` — gvfs's and KIO's scheme | nothing |

The platform is branched on **once**, in `sambaTarget`, which answers the URL and — on Windows
alone — the UNC path beside it. Carrying that path *is* "probe first": what the press branches on
afterwards is the path's presence, never the platform again, and off Windows there is nothing to
check and nothing probes.

## Why Windows is probed (D249)

**The opener reports nothing about a share it failed to bind.** `openExternal` resolves `true`
either way, because the failure is caught and drawn by VS Code's own main process, as its own
message box. None of that reaches the extension, so it cannot be trapped where the press is, and a
share the machine has not authenticated to is legible only to something that looks *before* opening.
The other half is that the `file:` URL does open a share the machine has already authenticated to —
with the probe in front of it, the unauthenticated case never reaches the opener at all.

The probe **spawns a command**: `cmd.exe /c dir <uncPath>`. It has to leave the extension host,
because VS Code's UNC gate refuses an in-process read of a UNC path before that read reaches the
network — so nothing done inside the host answers anything about the share. It is spawned
`windowsHide`, so a press never flashes a console window, and with `stdio: 'ignore'`, so a long
listing has no pipe to fill and cannot stall the check. **The exit code is the whole
classification**: `0` is reachable, every other exit is a failure, and so is a command that could
not be started at all. The probe comes to one of four answers: reachable, failed, timed out, or
cancelled. Only the first opens anything.

## A probe that did not reach the share

**Nothing opens.** What the operator gets instead is a warning that names the path, says to open
Explorer and paste it into the address bar, and carries one `Copy path` button that puts the UNC
path on the clipboard — the route into the share that works by hand. A dismissed message copies
nothing.

**Failures are not classified.** Which exit code means "reachable but not authenticated" is not
established here, and the command's own output is locale-dependent and so is never shown — so
every one of the three carries the same instructions and no error token of any kind, and they
differ only in what they say about the wait: a failure says the path could not be reached and
nothing more, the ceiling says how long it waited, and a cancel says the share was still
connecting.

## The wait is bounded twice and visible once

A probe still pending after `SHARE_PROBE_NOTICE_MS` (2 s) raises a **cancellable** progress
notification titled `KubeCoder: connecting to <uncPath>`. A share that answers promptly opens with
nothing on screen at all: the notice belongs to a wait, not to the press. The ceiling is
`SHARE_PROBE_CEILING_MS` (60 s) — armed inside the notice for the remainder of it, so it still
falls a full ceiling after the press — and it is that generous because an unauthenticated share
sits unanswered for a long time before Windows admits it. A probe that answers while the notice is
up dismisses it and opens; a cancel ends the press with the copy-path message.

**A check the ceiling or the operator ended is killed** — that it is a spawned command rather
than something running in the extension host is what makes it killable at all — and its answer is
dropped either way, so a share that turns up after the cancel opens nothing.

The opener's own answer is still read on both platforms and a `false` reported, though a share it
reached and could not bind is never one of them — that is what the probe is in front of. What the
file manager then draws is host behaviour the suite cannot reach ([testing.md](testing.md)).
