# Window-id routing — which window opens the panel (D143)

Several VS Code windows can be attached to one env pod at once. The worker's hub **sends every
open-session signal to every connected subscriber** (`opensession.Hub.Forward`) and deliberately
does not filter by window, because the extension is the decider. Without an identity, a session
started from one window's terminal would open a panel in all of them.

The design assumes each window runs its own extension host, and so its own subscriber and its own
injected variable reaching only its own terminals. **That is a VS Code runtime property this repo
cannot assert**; it is the premise the whole mechanism rests on, and it is checked live
([live-verification.md](live-verification.md)).

## The four steps

1. **The extension mints and injects.** On each activation it mints an opaque token
   (`lib/window.ts` `mintWindowId`, a `randomUUID`) and sets it on
   `context.environmentVariableCollection` as **`KUBECODER_VSCODE_WINDOW_ID`** (the `KUBECODER_`
   prefix rule, D106), so terminals this window creates inherit it. The collection is marked
   **`persistent = false`**: VS Code otherwise caches it per-extension-per-*workspace* and replays
   it before activation — and two windows on one env pod are the same workspace, so a persisted id
   would be shared by precisely the two windows the routing exists to tell apart. Opting out is what
   makes the id genuinely fresh per activation rather than a stale replay.
2. **`kc` carries it.** A `kc` run in such a terminal reads the variable once per invocation and
   sends it on both the create and the open-existing request; the worker puts it on the
   open-session signal as the optional `windowId` field, **omitted** when empty — so a signal with
   no originating window is byte-identical to an unrouted frame. The frame's other optional id, the
   [launch id](launch-id-channel.md), rides the same terms and is **not** part of any of this: it is
   never compared for routing, on either side.
3. **Each window decides.** `lib/plan.ts` `acceptsSignal` is the single statement of the *routing*
   rule on this side, applied by `planOpen` alongside the well-formed and dedup checks:

   > This window **accepts** a signal iff it carries no window id, **or** this window has no minted
   > id, **or** the two are equal — a verbatim compare, since the id is an opaque token.

   One kind of frame never reaches that rule: one carrying a launch id this window minted is
   answered first and opens nothing, because the panel it names is already open
   ([launch-id-channel.md](launch-id-channel.md)). For every other frame this predicate is the whole
   of the decision.

   A signal this window declines is logged in the output channel, since a panel that deliberately
   does not appear is otherwise undiagnosable.
4. **The window declares its id when it subscribes**, as a `?windowId=` query parameter on the SSE
   dial (`lib/window.ts` `declaredEventsPath`, percent-encoded). This is what keeps the worker's
   *emit-time deliverability* read honest: it counts only subscribers that would accept the signal,
   under the same predicate (`opensession.Accepts`). Without the declaration, `kc` would print its
   "Opening session … in VS Code…" confirmation for a signal every window declined, leaving a
   session with no panel anywhere. The declaration rides the consumer's `path` option, which
   `connect()` rebuilds on every attempt, so the indefinite reconnect loop re-declares for free.

The two sides must agree on the predicate — the worker states the same rule in `opensession.Accepts`
and reads it to compute deliverability, so a disagreement makes `kc` report a panel that never
opens.

## Both empty cases open

The asymmetry is deliberate, and it is the same fail-open reasoning as the restore flow's `mode`
filter. A signal with **no** window id — from Telegram, or `kc` in a plain pod shell — opens in
**every** window. And a window whose mint or injection failed keeps **both** halves consistent: it
declares nothing *and* filters nothing, so it opens everything.

Opening too much is merely the unrouted behaviour; opening nothing would be a silent total
regression of session restore. The two halves must fail open **together** — a window that filters but
does not declare, or declares but does not filter, puts `kc`'s report and reality back out of step.

A non-string `windowId` on either side reads as absent for the same reason. The worker omits the
field when empty and never sends a non-string, so it is not a real case, but coercing one would
match no window at all and drop the panel everywhere.

## Why an identity, and why an extension-minted one

The alternative discriminator was the session's **cwd** — let a window open the panel when the cwd
sits in one of its folders, the way the restore flow already scopes. It is fragile exactly where an
id is exact: two windows on one env pod are the same workspace and can have the **same** folder
open, so a cwd names no single window; and a session whose cwd is outside every window's folders —
the cross-folder Reconnect-tab case — has no owner at all, so a window would have to be *elected*,
which needs cross-window coordination the extension has no channel for. An id match needs none: each
window decides from the signal alone, against a value only it holds.

The id is **minted and injected by the extension** rather than read from a VS Code-native per-window
variable because no such variable is reliably available to a window running over a remote tunnel —
which is how these windows reach the env pod in the first place.

## What routing does not touch

Routing decides *which* windows open a panel, and nothing else. The no-focus and no-folder-scoping
rules of the [live path](open-session-events.md) are unchanged: a matching signal whose cwd is
outside every window folder still opens, in the carried cwd, and still never takes focus.

**The boot restore is unaffected.** `planRestore` works from the worker's session list, not from
signals; there is no window id on a restore and none is invented. Restore stays folder-scoped.
