'use strict';

// Thin vscode-aware wiring for the session-restore extension (slice 034, 047, 071).
//
// This is the only module that imports `vscode`; all decision logic lives in the
// pure lib/plan.js and lib/title.js, the one-shot HTTP read in lib/sessions.js,
// the long-lived open-session SSE consumer in lib/events.js, and the env-name
// read/watch in lib/envname.js. On activation it runs the restore once, registers
// the on-demand command, starts the SSE consumer so sessions created after startup
// open immediately, and contributes the window-title variable. Both the restore
// loop and the SSE handler open panels through the single openPanel helper.
//
// It never throws on activation (EX-08) with exactly one deliberate, documented
// exception: the registerWindowTitleVariable call at the end of activate is
// unguarded — see establishWindowTitle.

const vscode = require('vscode');
const { fetchSessions } = require('./lib/sessions');
const { startOpenSessionConsumer } = require('./lib/events');
const { planRestore, planOpen, acceptsSignal, isWellFormed } = require('./lib/plan');
const { buildTerminalOptions, sessionNameOfTerminal } = require('./lib/terminal');
const { mintWindowId, declaredEventsPath } = require('./lib/window');
const { composeWindowTitle } = require('./lib/title');
const { readEnvName, watchEnvName, ENV_NAME_DIR } = require('./lib/envname');

const SESSIONS_HOST = '127.0.0.1';
const SESSIONS_PORT = 44556;
const SESSIONS_PATH = '/local/sessions';
const SESSIONS_EVENTS_PATH = '/local/sessions/events';
const SESSIONS_TIMEOUT_MS = 1500;

// The env var carrying this window's id into the terminals it creates, read back by
// `kc` and put on the open-session signal (KUBECODER_ prefix per D106).
const WINDOW_ID_ENV_VAR = 'KUBECODER_VSCODE_WINDOW_ID';

// The single window-title variable this extension contributes (D175), the context key
// its value is plumbed through, and the workbench command that ties the two together.
// The registered name is exactly what the operator writes between ${ and } — no prefix
// is added — and it is a complete replacement for the built-in ${rootName}.
const TITLE_VARIABLE = 'kubecoderRootName';
const TITLE_CONTEXT_KEY = 'kubecoder.rootName';
const REGISTER_TITLE_VARIABLE_COMMAND = 'registerWindowTitleVariable';

// The env var carrying this pod's env-id. Read once: it is baked into the pod spec, so it
// cannot change without a new pod — and a new pod is a new extension host.
const ENV_ID_ENV_VAR = 'KUBECODER_ENVIRONMENT_ID';

let output = null;

// This window's minted id (slice 071, R1) — empty when the mint or the injection
// failed, which is the fail-open state: this window then declares nothing when it
// subscribes and opens every signal, exactly as it did before R1.
let windowId = '';

// The long-lived open-session SSE consumer (slice 047). It is stored at module
// scope so deactivate can stop it even though it is also registered as a
// context.subscriptions disposable (C3); set back to null once stopped.
let openConsumer = null;

// runRestore() is serialized by a single module-level in-flight guard so two
// near-simultaneous invocations (the onStartupFinished re-fire on a window reload
// racing the manual kubecoder.restoreSessions command) cannot interleave their
// window.terminals snapshot and createTerminal calls and double-open a panel
// (every createTerminal returns a new terminal; the host coalesces nothing).
// It serializes runs; the injected identity is what provides the compare.
// REQ-18 / EX-06.
let inFlight = null;

function log(message) {
  if (output) {
    output.appendLine(message);
  } else {
    console.log('[kubecoder-session-restore] ' + message);
  }
}

// Mint this window's id and inject it into the terminals this window creates, so a
// session started from one of them tells the worker which window asked (slice 071,
// R1). Returns the id, or '' when anything failed.
//
// persistent = false is load-bearing, not hygiene. VS Code otherwise caches the
// collection per-extension-per-WORKSPACE and replays it into terminals before this
// activation runs — and two windows on one env pod are the same workspace, so a
// persisted id would be shared by precisely the two windows the routing exists to
// tell apart (qa_log.md Q11). Opting out is what makes the id genuinely fresh per
// activation.
//
// A failure here must not fail activation (EX-08) and must not disable the
// extension: returning '' leaves this window opening every session, which is the
// pre-R1 behaviour. It is deliberately NOT the other way round — a window that
// filters on an id it never injected would open nothing at all.
function establishWindowId(context) {
  try {
    const id = mintWindowId();
    context.environmentVariableCollection.persistent = false;
    context.environmentVariableCollection.replace(WINDOW_ID_ENV_VAR, id);
    // Logged because the id is otherwise invisible: a panel that does not appear is
    // undiagnosable without it, and the operator's live multi-window test reads it
    // back from a terminal (LV-01).
    log('window id ' + id + ' injected as ' + WINDOW_ID_ENV_VAR);
    return id;
  } catch (err) {
    log(
      'window id mint/injection failed, this window opens every session: ' +
        (err && err.message ? err.message : err)
    );
    return '';
  }
}

// Contribute the ${kubecoderRootName} window-title variable (slice 071, R4 / D175), so
// the operator's own window.title template can put the environment's identity in the
// title bar. The extension contributes the variable and nothing else: it writes no VS
// Code settings and owns no title format string.
//
// The value is plumbed through a context key rather than passed to the command: the
// command binds a variable NAME to a context KEY, and the workbench resolves the key on
// every render. That indirection is what makes live tracking work — re-setting the key
// re-renders the title with no window reload, which is how a `kc env rename` shows up.
//
// The registerWindowTitleVariable call is deliberately UNGUARDED (qa_log.md Q5). It is an
// undocumented workbench command with no API stability contract, first shipped in VS Code
// 1.93.0 (hence the engines floor), and the operator accepted that knowingly: if a future
// VS Code drops or renames it, activation must fail loudly rather than silently degrade
// to a default title. That is the one deliberate exception to this file's never-throw-on-
// activation posture, which is why this runs last and its promise is what activate
// returns — everything else is already wired by the time it can fail.
function establishWindowTitle(context) {
  // The window's shape is captured once, at activation; only the display name is re-read
  // on a change. VS Code has no channel that would change the env-id under a running
  // extension host, and the folder/workspace a window was opened on is its identity.
  const workspaceFile = vscode.workspace.workspaceFile;
  const folders = vscode.workspace.workspaceFolders;
  const shape = {
    // `undefined` — not `[]` — in an empty window with nothing open.
    folderName: folders && folders.length > 0 ? folders[0].name : '',
    // `undefined` on a plain folder open; a Uri when a .code-workspace is open. Reduced
    // to plain data here so the composition stays vscode-free and unit-testable.
    workspaceFile: workspaceFile
      ? { scheme: workspaceFile.scheme, path: workspaceFile.path }
      : null,
    envId: process.env[ENV_ID_ENV_VAR],
  };

  function applyTitle() {
    const value = composeWindowTitle({
      // Re-read on every change: /run/kubecoder/env-name is the only live source for the
      // display name, and KUBECODER_ENVIRONMENT_NAME goes stale the moment it is renamed.
      displayName: readEnvName(ENV_NAME_DIR),
      folderName: shape.folderName,
      workspaceFile: shape.workspaceFile,
      envId: shape.envId,
    });
    log('window title ${' + TITLE_VARIABLE + '} = ' + value);
    return vscode.commands.executeCommand('setContext', TITLE_CONTEXT_KEY, value);
  }

  // Track a live `kc env rename`. There is no push channel for a rename, so the signal is
  // a watch on the directory holding the name file. Registered as a disposable so a
  // window reload does not leak the watcher, exactly like the output channel and the SSE
  // consumer.
  const watcher = watchEnvName(ENV_NAME_DIR, applyTitle);
  context.subscriptions.push({
    dispose() {
      watcher.close();
    },
  });

  // Set the key BEFORE registering the variable: an unset context key resolves to the
  // empty string rather than to a fallback, so registering first would render an empty
  // title segment until the first value landed.
  //
  // Registration is idempotent but permanent — the workbench dedupes by context key and
  // offers no unregister — so a re-activation is safe and there is deliberately no
  // teardown here pretending otherwise.
  return Promise.resolve(applyTitle()).then(() =>
    vscode.commands.executeCommand(
      REGISTER_TITLE_VARIABLE_COMMAND,
      TITLE_VARIABLE,
      TITLE_CONTEXT_KEY
    )
  );
}

// The session names the panels this extension opened are attached to — the input to
// the double-open guard at both snapshot sites. The identity is read back off each
// terminal's injected env rather than off its displayed name, so it survives the tab
// being retitled (lib/terminal.js sessionNameOfTerminal). Terminals this extension
// did not create carry no injected name and drop out here, so the operator's own
// shells can never be mistaken for session panels.
function openSessionNames() {
  return vscode.window.terminals
    .map((t) => sessionNameOfTerminal(t))
    .filter((name) => name !== '');
}

// The single create/attach/transient + dedup path, shared by the restore loop and
// the SSE open-on-event handler (C2) so there is literally one place that opens a
// session panel. It re-reads the live terminal set immediately before the create — a
// cheap complement to the restore loop's serialization that also covers any terminal
// the host opened between snapshot and create.
function openPanel(panel) {
  // Keyed on the injected identity, not on t.name. A foreign terminal reads as '',
  // and a panel descriptor's name is always non-empty, so a terminal this extension
  // did not create can never match.
  if (vscode.window.terminals.some((t) => sessionNameOfTerminal(t) === panel.name)) {
    log('skipping already-open session panel ' + panel.name);
    return;
  }

  log('opening terminal ' + panel.name + ' in ' + panel.cwd);
  // The terminal is created transient (isTransient: true, set in
  // buildTerminalOptions) so VS Code does not persist/revive it across a window
  // reload — the extension is the sole opener of session panels (EX-09). The
  // sparkle icon is constructed here because this is the only module that may
  // import `vscode`; the options object itself is built by the vscode-free
  // helper so the opt-out is unit-testable.
  //
  // The attach is the terminal's own process (shellPath/shellArgs from the
  // descriptor), so there is nothing to send: the panel comes up already attached,
  // with no shell in it.
  const terminal = vscode.window.createTerminal(
    buildTerminalOptions(panel, new vscode.ThemeIcon('sparkle'))
  );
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
  const panels = planRestore(sessions, folders, openSessionNames());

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

  // Before anything that can create a terminal or subscribe: the id has to be in the
  // environment collection ahead of the restore loop's terminals, and it is what the
  // SSE consumer declares below.
  windowId = establishWindowId(context);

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
  //
  // The dial declares this window's id (slice 071, R1) so the worker's emit-time
  // deliverability read counts only windows that would actually open the signal.
  // The declaration rides in the path, which the consumer rebuilds on every
  // reconnect, so it survives the indefinite reconnect loop.
  openConsumer = startOpenSessionConsumer({
    host: SESSIONS_HOST,
    port: SESSIONS_PORT,
    path: declaredEventsPath(SESSIONS_EVENTS_PATH, windowId),
    onSignal: (signal) => {
      try {
        // Read the live open panels' session names, then decide. planOpen applies
        // the well-formed + window-id + name-dedup checks but NO folder scoping
        // (C4): a cross-folder reconnect opens in the signal's own cwd. takeFocus is
        // always false on this path (C1).
        const panel = planOpen(signal, openSessionNames(), windowId);
        if (panel) {
          openPanel(panel);
          return;
        }
        // planOpen is the single decider; this only explains its null so a panel
        // that deliberately does not appear is diagnosable. The other nulls
        // (malformed, already open) are silent or logged by openPanel as before.
        //
        // The isWellFormed guard is what keeps that explanation honest without
        // depending on the order planOpen happens to apply its checks in: a signal
        // that is BOTH malformed and addressed elsewhere must not be reported as a
        // routing skip. lib/events.js already rejects such frames before onSignal
        // fires, so this is about the attribution being correct by construction
        // rather than by coincidence of a check order in another module.
        if (isWellFormed(signal) && !acceptsSignal(signal, windowId)) {
          log(
            'not opening ' +
              signal.name +
              ': signal is routed to window ' +
              signal.windowId +
              ', this window is ' +
              windowId
          );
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

  // Last, and returned: the only part of activation allowed to fail it (see
  // establishWindowTitle). Everything above is wired by the time this can reject.
  return establishWindowTitle(context);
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
