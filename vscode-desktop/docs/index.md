# Desktop VS Code extension documentation

Design and conventions for the KubeCoder **desktop** extension — the environment fleet in its own
Activity Bar panel, running UI-side in the operator's local VS Code. The in-pod session-restore
extension is a different subproject with a different remit
([vscode-extension/docs/index.md](../../vscode-extension/docs/index.md)).

This page is a pure fan-out: one line per doc — read the entry for the area you are changing.

## What it is

- [conventions.md](conventions.md) — the remit (D229: the whole fleet, from a window attached to
  nothing), what it does not do (D231: never the notification channel — that is the bot's, global
  where a window is local), why it is a second extension rather than a mode of the in-pod one, the
  ids it contributes into a window shared with that extension, the `vscode`-free `lib/` rule and its one
  type-only exception, zero runtime dependencies, and the failure posture that decides what reaches
  the operator.

## Holding the fleet

- [fleet-state.md](fleet-state.md) — subscribe-then-fetch and why the order is lossless, what each
  of the five frame kinds it takes does to the store and which views each change moves, the natural
  label order rows are listed in, the withheld environment that keeps its row and its session set
  where the fetch drops the rest (D248), the SSE parser and the two fields that cross its boundary,
  the reconnect ladder and the halt on a refused credential, and the connection indicator.
- [credential.md](credential.md) — one opaque credential in `SecretStorage` read once at
  activation as a gate that never rejects, the four call outcomes and which of them judge the
  credential, the context key the first-run welcome is gated on — published before anything is
  registered, and carrying a fourth state for a keychain that would not answer — and the enrollment
  flow's client half with the four poll states and their recoveries.

## The environment view

- [environment-lists.md](environment-lists.md) — the default list that hides the cleanly stopped
  and the cleanly managed, the attached environment always in it, and the hidden list of the rest
  (D298); the empty list's welcome and its context key, the title's eye and Back swap and the
  swap back a start makes, the description naming the hidden list and counting what the default
  list hides under a title that never changes, nothing persisted, and the "Open Environment…"
  pick: every environment under three separators, then the picked one's row verbs.
- [environment-rows.md](environment-rows.md) — the bare label and the stable row id, the status
  icon with its one warning override and the pending start's spinner, the hover as the bot's card
  minus the SSH and SMB lines and every length budget plus the managing client, why the hover is
  not an icon-bearing string, and the two synthetic `resourceUri` schemes one decoration provider
  serves — the attached marker and managed badge, and the muted session row.
- [row-actions.md](row-actions.md) — the `contextValue`-of-tokens mechanism and the reserved
  button order, D232's rule that status decides what the row offers, the lifecycle slot per status
  with its two-button `error` state and a pending start leaving it, the context menu gated verb for
  verb as the bot's is, the stale-press re-check, the same tokens read off the row by the
  "Open Environment…" pick, the confirmations and what each names, the create picker, and the view
  title's actions with the help verb's controller-derived URL.
- [samba-open.md](samba-open.md) — the folder button's three gates, the URL each platform's opener
  takes and the one place the platform is branched on, the spawned `cmd /c dir` in front of the
  Windows open and why the opener cannot report the failure itself (D249), the copy-path message an
  unreachable share gets and why its three failures are not told apart, and the notice at 2 s, the
  ceiling at 60 s and the check an abandoned wait kills.
- [open-transports.md](open-transports.md) — one open pair per configured transport, on a `running`
  row and none other, the two settings that gate them and the whole pair the attached row drops,
  reading the `307` rather than following it and why the URI is never composed locally, the tunnel
  start flow and its device login, resolving which environment this window is attached to from the
  workspace authority, and the marker.
- [sessions.md](sessions.md) — the rows off the stream's `sessions` frame with nothing fetched or
  cached, the twistie drawn on content alone, the two muted rows — headless below the interactive
  block, and every row under a non-running environment, which carries no verb at all — the row, the
  verbs and the two halves of the launch-folder picker, and the cross-extension command the attach
  invokes, which focuses the panel a session already has.
- [timers-view.md](timers-view.md) — the third view, between the environments and capacity: every
  project's timers off the store's timer map with nothing fetched, the day watch that redraws the
  view when a timer's zone changes day, the stable title order, the row's times in the timer's own
  zone and its five icons, a one-off's retries and error state, the uncapped hover, and Run Now and
  Delete with the store re-read on every press.
- [capacity-view.md](capacity-view.md) — the last view: the four things that ask for a read and
  the one timer that serves them, the tick under a quiet fleet and the floor under a busy one, the
  four rows and the two figures that may exceed their apparent ceiling, and the count row's two
  warning states.

## Build and delivery

- [packaging.md](packaging.md) — what CI packages and the version manifest beside it (D230), how
  the manual sidecar and the pod ingress publish both from the serving instance's own origin, which
  the sidecar writes into the package as soon as there is one (D316), and the self-update loop: quiet end to
  end and asking nothing (D239), one uncoordinated window at a time, the one field that is its whole
  memory, and the per-version VSIX no window can hand over half-written.
- [testing.md](testing.md) — the compiled-suite layout and the two-step component gate, the
  pure-module and wiring-harness fixture patterns, injected timers and the stepped clock, why the
  manifest is matched rather than compared, and what only a live VS Code can prove.

## Maintaining this index

One line per doc, and nothing that belongs inside the doc itself. Add a line when a doc is added,
delete it when a doc is removed — no stale links, no tombstones.
