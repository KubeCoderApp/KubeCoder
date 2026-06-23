'use strict';

// Thin vscode-aware wiring for the session-restore extension (slice 034).
//
// This is the only module that imports `vscode`; all decision logic lives in the
// pure lib/plan.js, and the HTTP read in the vscode-free lib/sessions.js. On
// activation it runs the restore once and registers the on-demand command. It
// never throws on activation (EX-08).

const vscode = require('vscode');
const { fetchSessions } = require('./lib/sessions');
const { planRestore } = require('./lib/plan');
const { buildTerminalOptions } = require('./lib/terminal');

const SESSIONS_HOST = '127.0.0.1';
const SESSIONS_PORT = 44556;
const SESSIONS_PATH = '/local/sessions';
const SESSIONS_TIMEOUT_MS = 1500;

let output = null;

// runRestore() is serialized by a single module-level in-flight guard so two
// near-simultaneous invocations (the onStartupFinished re-fire on a window reload
// racing the manual kubecoder.restoreSessions command) cannot interleave their
// window.terminals snapshot and createTerminal calls and double-open a panel
// (VS Code does not enforce unique terminal names). REQ-18 / EX-06.
let inFlight = null;

function log(message) {
  if (output) {
    output.appendLine(message);
  } else {
    console.log('[kubecoder-session-restore] ' + message);
  }
}

async function runRestoreOnce() {
  const sessions = await fetchSessions({
    host: SESSIONS_HOST,
    port: SESSIONS_PORT,
    path: SESSIONS_PATH,
    timeoutMs: SESSIONS_TIMEOUT_MS,
  });

  const folders = (vscode.workspace.workspaceFolders ?? []).map(
    (f) => f.uri.fsPath
  );
  const openNames = vscode.window.terminals.map((t) => t.name);
  const panels = planRestore(sessions, folders, openNames);

  for (const panel of panels) {
    // Re-read the live terminal set immediately before each create — a cheap
    // complement to serialization that also covers any terminal the host opened
    // between snapshot and create.
    if (vscode.window.terminals.some((t) => t.name === panel.name)) {
      log('skipping already-open terminal ' + panel.name);
      continue;
    }

    log('opening terminal ' + panel.name + ' in ' + panel.cwd);
    // The terminal is created transient (isTransient: true, set in
    // buildTerminalOptions) so VS Code does not persist/revive it across a window
    // reload — the extension is the sole opener of session panels (EX-09). The
    // sparkle icon is constructed here because this is the only module that may
    // import `vscode`; the options object itself is built by the vscode-free
    // helper so the opt-out is unit-testable.
    const terminal = vscode.window.createTerminal(
      buildTerminalOptions(panel, new vscode.ThemeIcon('sparkle'))
    );
    // sendText appends a newline by default so the attach line executes.
    terminal.sendText(panel.command);
    // show(false) focuses the first panel; show(true) reveals the rest without
    // stealing focus (EX-05).
    terminal.show(!panel.takeFocus);
  }
}

// The serialized wrapper. If a run is in flight, await it and return rather than
// starting a second, interleaving run.
function runRestore() {
  if (inFlight) {
    return inFlight;
  }
  inFlight = runRestoreOnce().finally(() => {
    inFlight = null;
  });
  return inFlight;
}

function activate(context) {
  output = vscode.window.createOutputChannel('KubeCoder Session Restore');
  context.subscriptions.push(output);

  context.subscriptions.push(
    vscode.commands.registerCommand('kubecoder.restoreSessions', () =>
      // Mirror the activation catch so the on-demand command never surfaces an
      // unhandled rejection either (parity with the activation path below).
      runRestore().catch((err) => {
        log('restore failed: ' + (err && err.message ? err.message : err));
      })
    )
  );

  // Run once on activation, wrapped so a thrown/rejected error never surfaces as
  // a failed activation (EX-08).
  Promise.resolve()
    .then(() => runRestore())
    .catch((err) => {
      log('restore failed on activation: ' + (err && err.message ? err.message : err));
    });
}

function deactivate() {}

module.exports = { activate, deactivate };
