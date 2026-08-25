// vscode-free window identity for the session-restore extension (slice 071, R1).
//
// Each VS Code window connected to an env pod runs its own extension host, and the
// worker fans every open-session signal out to every connected window. Without an
// identity, a session started from one window's terminal opens a panel in ALL of
// them. This module mints the per-window token that fixes that and builds the
// subscribe URL that declares it; `lib/plan.ts` holds the matching rule
// (acceptsSignal) and `extension.ts` does the vscode-bound injection.
//
// It mints the other opaque token this window injects too — the per-panel launch id
// (slice 131, R2). The two are not the same identity and must not be confused: a
// window id names a window and rides the window-wide environment collection, a launch
// id names ONE panel and rides that panel's own env block.
//
// It is `vscode`-free (node:crypto only) so both halves are unit-testable with no
// live VS Code host.

import { randomUUID } from 'node:crypto';

// mintWindowId returns a fresh opaque token identifying this window. It is minted
// per activation and never persisted: the EnvironmentVariableCollection VS Code
// caches is per-extension-per-WORKSPACE, and two windows on one env pod are the
// same workspace — so a persisted id would collide across precisely the two windows
// the routing exists to tell apart (qa_log.md Q11).
//
// The token is opaque on both sides: the worker neither parses nor validates it,
// and both sides compare it verbatim. A UUID is used only because it is collision-
// free without coordination; nothing reads structure out of it.
export function mintWindowId(): string {
  return randomUUID();
}

// mintLaunchId returns a fresh opaque token identifying ONE panel this window opens
// for Start Claude Session, minted per press: two presses in one window mint two ids.
// The panel's picker decides which session it lands on, so there is no name to inject
// at create time — the id goes in instead, `kc` puts it on the open-session signal,
// and the frame carrying it back tells this window which session that panel is on
// (slice 131, R2; the rule for reading such a frame is lib/plan.ts isOwnLaunch).
//
// Opaque on both sides, like the window id: the worker never parses or validates it,
// and a UUID is used only because it is collision-free without coordination.
export function mintLaunchId(): string {
  return randomUUID();
}

// declaredEventsPath builds the open-session SSE subscribe path carrying this
// window's declaration — `?windowId=<id>` — which is what makes the worker's
// emit-time deliverability read routing-aware (it counts only subscribers that
// would accept the signal, so `kc` falls back to attaching in place instead of
// falsely reporting that a panel opened).
//
// It is carried in the URL rather than a header precisely because the consumer
// rebuilds its request from the path on EVERY reconnect, so an indefinitely
// reconnecting window re-declares for free (CT-28).
//
// A window with no minted id declares NOTHING — the base path, byte-identical to
// the pre-R1 request. An omitted declaration means "declared none" worker-side,
// which accepts every signal, so a window whose mint failed keeps opening
// everything. That is the same fail-open direction acceptsSignal takes, and the
// two must fail open together: a window that filters but does not declare (or
// declares but does not filter) reintroduces the failure Q11 exists to remove.
//
// The id is taken as `unknown` for that same reason: a mint that produced something
// other than a string declares nothing rather than declaring a coerced token.
export function declaredEventsPath(basePath: string, windowId: unknown): string {
  if (typeof windowId !== 'string' || windowId.length === 0) {
    return basePath;
  }
  return basePath + '?windowId=' + encodeURIComponent(windowId);
}
