# Open Files over SMB

The folder button on an environment row, the URL each platform hands its own file manager, and
the read that goes in front of the Windows one. The row's other verbs are
[row-actions.md](row-actions.md).

The folder button is on a row under three gates, the same three the bot's card runs for its SMB
line: the deployment composes the Samba sidecar, the environment is `running`, and its DNS name is
populated.

The share is fixed at `/work` and carries no username — the share is authenticated and the client
prompts for the account, so baking one in only makes the path wrong for everyone else. Both
platforms hand a URL to the desktop's own external opener; what differs is the form of the path,
and whether anything runs before the open:

| Platform | The URL the opener takes | Before the open |
| --- | --- | --- |
| Windows | `file://<dnsName>/work`, which *is* the UNC path `\\<dnsName>\work` | the UNC path is read — a read that did not reach the share opens nothing |
| everything else | `smb://<dnsName>/work` — gvfs's and KIO's scheme | nothing |

The platform is branched on **once**, in `sambaTarget`, which answers the URL and — on Windows
alone — the UNC path beside it. Carrying that path *is* "probe first": what the press branches on
afterwards is the path's presence, never the platform again, and off Windows there is nothing to
read and nothing probes.

## Why Windows is probed (D249)

**The opener reports nothing about a share it failed to bind.** `openExternal` resolves `true`
either way, because the failure is caught and drawn by VS Code's own main process, as its own
message box. None of that reaches the extension, so it cannot be trapped where the press is, and a
share the machine has not authenticated to is legible only to something that looks *before* opening.
The other half is that the `file:` URL does open a share the machine has already authenticated to —
with the probe in front of it, the unauthenticated case never reaches the opener at all.

The probe is a **directory read** of the UNC path — `opendir` and an immediate close, because
reachability is the whole question and a share's entries are never wanted. It comes to one of four
answers: reachable, failed, timed out, or cancelled. Only the first opens anything.

## A probe that did not reach the share

**Nothing opens.** What the operator gets instead is a warning that names the path, says to open
Explorer and paste it into the address bar, and carries one `Copy path` button that puts the UNC
path on the clipboard — the route into the share that works by hand. A dismissed message copies
nothing.

**Failures are not classified.** Which error code means "reachable but not authenticated" is not
established here, so every one of the three gets the same instructions and they differ only in what
they say about the wait: a failed read carries the operating system's own code as-is, the ceiling
says how long it waited, and a cancel says the share was still connecting and carries no code at
all.

## The wait is bounded twice and visible once

A probe still pending after `SHARE_PROBE_NOTICE_MS` (2 s) raises a **cancellable** progress
notification titled `KubeCoder: connecting to <uncPath>`. A share that answers promptly opens with
nothing on screen at all: the notice belongs to a wait, not to the press. The ceiling is
`SHARE_PROBE_CEILING_MS` (60 s) — armed inside the notice for the remainder of it, so it still
falls a full ceiling after the press — and it is that generous because an unauthenticated share
sits unanswered for a long time before Windows admits it. A probe that answers while the notice is
up dismisses it and opens; a cancel ends the press with the copy-path message.

**The read itself is never cancelled**: Node offers no abort for it, so a probe the ceiling or the
operator ended is left to settle on its own and its answer is dropped — a share that turns up after
the cancel opens nothing.

The opener's own answer is still read on both platforms and a `false` reported, though a share it
reached and could not bind is never one of them — that is what the probe is in front of. What the
file manager then draws is host behaviour the suite cannot reach ([testing.md](testing.md)).
