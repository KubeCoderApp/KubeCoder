'use strict';

// Thin vscode-aware wiring for the session-restore extension (slice 034, 047).
//
// This is the only module that imports `vscode`; all decision logic lives in the
// pure lib/plan.js, the one-shot HTTP read in lib/sessions.js, and the long-lived
// open-session SSE consumer in lib/events.js. On activation it runs the restore
// once, registers the on-demand command, and starts the SSE consumer so sessions
// created after startup open immediately. Both the restore loop and the SSE
// handler open panels through the single openPanel helper. It never throws on
// activation (EX-08).

const vscode = require('vscode');
const { fetchSessions } = require('./lib/sessions');
const { startOpenSessionConsumer } = require('./lib/events');
const { planRestore, planOpen } = require('./lib/plan');
const { buildTerminalOptions } = require('./lib/terminal');

const SESSIONS_HOST = '127.0.0.1';
const SESSIONS_PORT = 44556;
const SESSIONS_PATH = '/local/sessions';
const SESSIONS_EVENTS_PATH = '/local/sessions/events';
const SESSIONS_TIMEOUT_MS = 1500;

let output = null;

// The long-lived open-session SSE consumer (slice 047). It is stored at module
// scope so deactivate can stop it even though it is also registered as a
// context.subscriptions disposable (C3); set back to null once stopped.
let openConsumer = null;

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

// The single create/attach/transient + name-dedup path, shared by the restore
// loop and the SSE open-on-event handler (C2) so there is literally one place that
// opens a session panel. It re-reads the live terminal set immediately before the
// create — a cheap complement to the restore loop's serialization that also covers
// any terminal the host opened between snapshot and create.
function openPanel(panel) {
  if (vscode.window.terminals.some((t) => t.name === panel.name)) {
    log('skipping already-open terminal ' + panel.name);
    return;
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
  // show(false) focuses the panel; show(true) reveals it without stealing focus.
  // On the restore path only index 0 sets takeFocus; on the SSE path takeFocus is
  // always false so an async open never yanks focus (EX-05 / C1).
  terminal.show(!panel.takeFocus);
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
    openPanel(panel);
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

  // Start the long-lived open-session SSE consumer (slice 047). Newly-created
  // sessions (Telegram or in-pod CLI) push an open-session signal here; the
  // startup one-shot restore handles sessions present at boot, and the two are
  // complementary — a session present at boot is not double-opened because
  // openPanel re-reads the live terminal set and planOpen dedupes by name (EX-04).
  // The consumer never throws (it reconnects best-effort, EX-03); per-signal work
  // is wrapped so a thrown error still never surfaces as a failed activation.
  openConsumer = startOpenSessionConsumer({
    host: SESSIONS_HOST,
    port: SESSIONS_PORT,
    path: SESSIONS_EVENTS_PATH,
    onSignal: (signal) => {
      try {
        // Read the live open-terminal names, then decide. planOpen applies the
        // well-formed + name-dedup check but NO folder scoping (C4): a cross-folder
        // Ctrl+A reconnect opens in the signal's own cwd. takeFocus is always false
        // on this path (C1).
        const openNames = vscode.window.terminals.map((t) => t.name);
        const panel = planOpen(signal, openNames);
        if (panel) {
          openPanel(panel);
        }
      } catch (err) {
        log('open-session signal failed: ' + (err && err.message ? err.message : err));
      }
    },
  });

  // Register the consumer as a disposable so the host tears it down on shutdown:
  // stop the reconnect loop and abort/destroy the in-flight request + socket (C3).
  context.subscriptions.push({
    dispose() {
      if (openConsumer) {
        openConsumer.stop();
        openConsumer = null;
      }
    },
  });
}

function deactivate() {
  // Belt-and-braces with the context.subscriptions disposable above: if the host
  // calls deactivate without disposing subscriptions, still stop the consumer.
  if (openConsumer) {
    openConsumer.stop();
    openConsumer = null;
  }
}

module.exports = { activate, deactivate };
