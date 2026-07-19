'use strict';

// vscode-free window identity for the session-restore extension (slice 071, R1).
//
// Each VS Code window connected to an env pod runs its own extension host, and the
// worker fans every open-session signal out to every connected window. Without an
// identity, a session started from one window's terminal opens a panel in ALL of
// them. This module mints the per-window token that fixes that and builds the
// subscribe URL that declares it; `lib/plan.js` holds the matching rule
// (acceptsSignal) and `extension.js` does the vscode-bound injection.
//
// It is `vscode`-free (node:crypto only) so both halves are unit-testable with no
// live VS Code host.

const { randomUUID } = require('node:crypto');

// mintWindowId returns a fresh opaque token identifying this window. It is minted
// per activation and never persisted: the EnvironmentVariableCollection VS Code
// caches is per-extension-per-WORKSPACE, and two windows on one env pod are the
// same workspace — so a persisted id would collide across precisely the two windows
// the routing exists to tell apart (qa_log.md Q11).
//
// The token is opaque on both sides: the worker neither parses nor validates it,
// and both sides compare it verbatim. A UUID is used only because it is collision-
// free without coordination; nothing reads structure out of it.
function mintWindowId() {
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
function declaredEventsPath(basePath, windowId) {
  if (typeof windowId !== 'string' || windowId.length === 0) {
    return basePath;
  }
  return basePath + '?windowId=' + encodeURIComponent(windowId);
}

module.exports = { mintWindowId, declaredEventsPath };
