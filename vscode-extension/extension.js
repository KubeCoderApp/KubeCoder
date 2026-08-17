'use strict';

// Thin vscode-aware wiring for the session-restore extension (slice 034, 047, 071)
// and the environment warning surface (slice 120).
//
// This is the only module that imports `vscode`; all decision logic lives in the
// pure lib/plan.js, lib/title.js and lib/warnings.js, the one-shot HTTP read in
// lib/sessions.js, the two long-lived SSE consumers in lib/events.js, the
// viewer-presence reporter in lib/viewers.js, the env-name read/watch in lib/envname.js,
// the controller surface-① client in lib/controller.js, and the palette commands' shape
// and precondition in lib/commands.js and lib/project.js. On activation it runs the
// restore once, registers the palette commands, starts the open-session consumer so
// sessions created after startup open immediately, starts the viewer reporter so the
// worker can tell a live panel from a phantom tmux client, reads the environment's issue
// list to stand up the warning surface, subscribes to the worker's setup-progress level
// so a setup failure landing after activation still reaches that surface, and contributes
// the window-title variable. Both the restore loop and the SSE handler open panels
// through the single openPanel helper.
//
// It never throws on activation (EX-08) with exactly one deliberate, documented
// exception: the registerWindowTitleVariable call at the end of activate is
// unguarded — see establishWindowTitle.

const vscode = require('vscode');
const { fetchSessions } = require('./lib/sessions');
const { startOpenSessionConsumer, startSetupProgressConsumer } = require('./lib/events');
const { startViewerReporter } = require('./lib/viewers');
const {
  planRestore,
  planOpen,
  acceptsSignal,
  isOwnLaunch,
  isWellFormed,
} = require('./lib/plan');
const { buildTerminalOptions, sessionNameOfTerminal } = require('./lib/terminal');
const {
  startSessionCommand,
  buildStopDialog,
  stopConfirmed,
  projectTask,
  buildLaunchedCommandOptions,
  buildProjectTaskPresentation,
  launchIdOfTerminal,
  describeCommand,
  resolveWorkRoot,
  PROJECT_COMMANDS,
  START_SESSION_COMMAND,
  STOP_COMMAND,
} = require('./lib/commands');
const {
  planProjectCommand,
  followManifestOffer,
  missingManifestReport,
  unresolvedReport,
  writeFailureMessage,
} = require('./lib/project');
const { mintWindowId, mintLaunchId, declaredEventsPath } = require('./lib/window');
const { composeWindowTitle } = require('./lib/title');
const { readEnvName, watchEnvName, ENV_NAME_DIR } = require('./lib/envname');
const {
  readControllerConfig,
  fetchEnvironment,
  requestRestart,
  requestStop,
} = require('./lib/controller');
const {
  warningPresentation,
  restartingPresentation,
  buildNotification,
  followNotification,
  buildRestartDialog,
  restartConfirmed,
  failureCause,
  afterRestartOutcome,
} = require('./lib/warnings');

const SESSIONS_HOST = '127.0.0.1';
const SESSIONS_PORT = 44556;
const SESSIONS_PATH = '/local/sessions';
const SESSIONS_EVENTS_PATH = '/local/sessions/events';
const SETUP_EVENTS_PATH = '/local/setup/events';
const VIEWERS_PATH = '/local/viewers';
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

// The status-bar item's click target (slice 120). Deliberately NOT in package.json
// contributes, so the palette offers no manual entry point: the surface's only two
// entry points are the item itself and the startup notification's Restart button.
const WARNINGS_COMMAND = 'kubecoder.environmentWarnings';

let output = null;

// This window's minted id (slice 071, R1) — empty when the mint or the injection
// failed, which is the fail-open state: this window then declares nothing when it
// subscribes and opens every signal, exactly as it did before R1.
let windowId = '';

// The session names reported back through the launch-id channel (slice 131, R2),
// keyed by the launch id of the Start Claude Session panel each belongs to. That panel
// carries no session name at create time — the picker inside it decides — so its
// identity arrives on the open-session signal its `kc` emits, and this is where it is
// held for the double-open guard.
//
// Liveness belongs to the live terminal set, not to this map: openSessionNames counts
// an entry only while its panel is open, so a recording cannot outlive its panel and
// suppress a restore that should legitimately re-open that session.
const launchedSessionNames = new Map();

// The long-lived open-session SSE consumer (slice 047). It is stored at module
// scope so deactivate can stop it even though it is also registered as a
// context.subscriptions disposable (C3); set back to null once stopped.
let openConsumer = null;

// The viewer-presence reporter (slice 108), held at module scope for the same reason as
// the SSE consumer: deactivate stops its heartbeat even if the host never disposed the
// subscription. Set back to null once stopped.
let viewerReporter = null;

// runRestore() is serialized by a single module-level in-flight guard so two
// near-simultaneous invocations (the onStartupFinished re-fire on a window reload
// racing the manual kubecoder.restoreSessions command) cannot interleave their
// window.terminals snapshot and createTerminal calls and double-open a panel
// (every createTerminal returns a new terminal; the host coalesces nothing).
// It serializes runs; the injected identity is what provides the compare.
// REQ-18 / EX-06.
let inFlight = null;

// The warning surface's state (slice 120, slice 155). The activation read sets it, and
// so does the one further read taken when advisory setup leaves `running`; the item is
// disposed and nulled again on a read that returns no issues.
let controllerConfig = null;
let lastEnvironment = null;
let warningItem = null;

// The command behind the item and the notification's button, registered with the first
// surface this activation stands up and kept for the life of the activation: a retired
// item leaves it registered, because re-registering the same id throws and runWarningFlow
// already refuses to run without an item.
let warningCommand = null;

// The setup-progress consumer (slice 155), held at module scope like the two loops
// above so deactivate stops it even if the host never disposed the subscription. It
// stops itself once it has fired.
let setupConsumer = null;

// Every issues read runs through this queue, one at a time, so the last read issued is
// the last one applied. A pod whose advisory setup already finished answers the
// setup-progress level on connect, which puts that read in flight alongside the
// activation read it followed; unserialized, the older snapshot can answer last and put
// the surface back to what it showed before the failure.
let surfaceReads = Promise.resolve();

// The restart flow's serialization, the same module-level in-flight pattern as
// runRestore: a second entry-point activation while a flow (dialog + restart) is under
// way awaits the running one rather than opening a second dialog over an in-flight
// restart, so the item can never show two overlapping states.
let warningFlowInFlight = null;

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
// the double-open guard at every snapshot site. A panel's identity comes from one of
// two places, never both:
//
//   - the name injected at create time and read back off the terminal's own env, which
//     survives the tab being retitled (lib/terminal.js sessionNameOfTerminal). That is
//     every restore/SSE panel, whose session is known before it is opened.
//   - the name recorded off the frame this panel's own `kc` emitted, keyed by the
//     launch id injected instead (slice 131, R2). That is the Start Claude Session
//     panel, whose session the picker inside it decides.
//
// Terminals this extension did not create carry neither and drop out here, so the
// operator's own shells can never be mistaken for session panels. Reading the recorded
// names off the LIVE terminal set is what retires a recording with its panel.
function openSessionNames() {
  const names = [];
  for (const terminal of vscode.window.terminals) {
    const injected = sessionNameOfTerminal(terminal);
    if (injected !== '') {
      names.push(injected);
      continue;
    }
    const recorded = launchedSessionNames.get(launchIdOfTerminal(terminal));
    if (recorded) {
      names.push(recorded);
    }
  }
  return names;
}

// The launch ids of the panels Start Claude Session opened that are still open — the
// "did this window launch it, and is it still here" half of the frame read.
function launchedPanelIds() {
  return vscode.window.terminals
    .map((terminal) => launchIdOfTerminal(terminal))
    .filter((id) => id !== '');
}

// The pids this window claims as its viewers (slice 108). BOTH kinds of panel this
// extension opens are tmux clients and both have to be claimed — a client no window ever
// claimed is one the worker's reaper never heals — so the filter is "carries either
// injected identity", the session name or the launch id, and a terminal this extension
// did not create carries neither and drops out.
//
// `Terminal.processId` is the panel's OWN process: `kc session attach` execs into
// `tmux attach` without forking, so the pid the host reports IS the tmux client's
// (docs/panel-lifecycle.md). A launched panel whose picker is still up is not a client
// yet; reporting its pid costs nothing — the worker matches reports against tmux, which
// is authoritative — and the heartbeat is what adopts it once it becomes one.
//
// Each panel's read is handed over on its own, unjoined: the host owns that thenable and
// a panel whose process never reported may never settle it, which lib/viewers.js bounds
// and isolates so one such panel drops out instead of silencing the whole window.
//
// The terminal object is the panel's identity across reports, and `read` is called at
// most once per panel: a session panel is transient (EX-09) and has exactly one process,
// so its `Terminal.processId` is one thenable that settles once — reading it again per
// heartbeat only piles reactions onto a panel that never answers.
function collectViewerPanels() {
  return vscode.window.terminals
    .filter(
      (terminal) => sessionNameOfTerminal(terminal) !== '' || launchIdOfTerminal(terminal) !== ''
    )
    .map((terminal) => ({ key: terminal, read: () => terminal.processId }));
}

// Report now rather than at the next heartbeat, on the two events that change the set.
function reportViewers() {
  if (viewerReporter) {
    viewerReporter.report();
  }
}

// The single create/attach/transient + dedup path, shared by the restore loop and
// the SSE open-on-event handler (C2) so there is literally one place that opens a
// session panel. It re-reads the live terminal set immediately before the create — a
// cheap complement to the restore loop's serialization that also covers any terminal
// the host opened between snapshot and create.
function openPanel(panel) {
  // Keyed on the panels' identities, not on t.name — the same list the planners
  // dedupe against, so the two guards can never disagree about what is already open.
  // A foreign terminal contributes nothing to it and a panel descriptor's name is
  // always non-empty, so a terminal this extension did not create can never match.
  if (openSessionNames().includes(panel.name)) {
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

// Start Claude Session (slice 107, R4). It is openPanel's launch model on a different
// descriptor: the command is the panel's OWN process (shellPath/shellArgs), so there is
// nothing to send — the panel comes up already running it, and closes when the operator
// leaves the session rather than dropping them at a prompt. Nothing is typed into a shell
// because there is no shell.
//
// The panel carries a freshly minted launch id in place of a session name, because the
// picker inside it decides which session it lands on (slice 131, R2): its `kc` puts
// that id on the open-session signal it emits, and the frame coming back is what gives
// this panel an identity the double-open guard can see.
function runLaunchedCommand(spec) {
  log('launching ' + describeCommand(spec) + ' in ' + spec.cwd);
  const terminal = vscode.window.createTerminal(
    buildLaunchedCommandOptions(spec, new vscode.ThemeIcon('sparkle'))
  );
  // The operator picked this entry out of the palette, so the panel takes focus.
  terminal.show();
}

// The `kc project` verbs (slice 107 R5; slice 131 R1). Deliberately NOT the model above:
// the verb runs as a TASK, because its terminal has to outlive the command — a build that
// fails must leave its output on screen, where a launched process exiting takes the panel
// and the output with it.
//
// The task is the operator's ruled `tasks.json` definition constructed in code, because
// nothing may be written into a repository's .vscode/ (D073). It is executed directly and
// never provided: no taskDefinitions is contributed and no TaskProvider is registered, so
// nothing appears under "Tasks: Run Task".
function runProjectTask(spec) {
  log('running ' + spec.command + ' in ' + spec.cwd);
  const task = new vscode.Task(
    { type: spec.type },
    vscode.TaskScope.Workspace,
    spec.label,
    spec.source,
    new vscode.ShellExecution(spec.command, { cwd: spec.cwd }),
    // No problem matchers, per the ruling — scanning build output is not what the move
    // to tasks was for.
    []
  );
  // The operator picked this entry out of the palette, so the terminal is revealed and
  // takes focus.
  task.presentationOptions = buildProjectTaskPresentation(
    vscode.TaskPanelKind.Dedicated,
    vscode.TaskRevealKind.Always
  );
  return vscode.tasks.executeTask(task);
}

// The absent-manifest offer (slice 107, R5). The absent case is the common one — most
// repos carry no `.kubecoder/project.yaml` — so it gets a button rather than a bare
// failure, and accepting writes a starter file and opens it. The file is honest about
// configuring nothing: it is all comments (lib/project.js EXAMPLE_MANIFEST).
//
// A manifest that appeared since the check is opened, not overwritten, so the 'exists'
// outcome joins 'created' here.
async function offerProjectManifest(repoDir, verb) {
  const report = missingManifestReport(repoDir, verb);
  const written = await followManifestOffer(
    vscode.window.showErrorMessage(report.message, report.button),
    report,
    repoDir
  );
  if (written === null) {
    return;
  }
  if (written.outcome === 'failed') {
    log('project manifest create failed: ' + written.reason);
    vscode.window.showErrorMessage(writeFailureMessage(written));
    return;
  }
  log('project manifest ' + written.outcome + ' at ' + written.path);
  const document = await vscode.workspace.openTextDocument(written.path);
  await vscode.window.showTextDocument(document);
}

// F1 → "KubeCoder: Build Project" and its five siblings (slice 107, R5). The routing —
// run, offer, or report no repo — is planProjectCommand's, taken at invocation over the
// env's primary repo, so nothing is cached and a manifest written since activation just
// works. This is the host half: the task, the notification and the editor.
async function runProjectCommand(spec) {
  const plan = planProjectCommand(spec, process.env, resolveWorkRoot(process.env));
  if (plan.action === 'unresolved') {
    log('project command ' + spec.verb + ' not run: ' + plan.reason);
    vscode.window.showErrorMessage(unresolvedReport(plan.reason).message);
    return;
  }

  if (plan.action === 'offer') {
    await offerProjectManifest(plan.dir, spec.verb);
    return;
  }

  return runProjectTask(projectTask(spec.verb, plan.dir));
}

// Apply a lib/warnings.js presentation to the standing item. The ThemeColor is
// constructed here because only this module may import vscode; the pure module hands
// back the colour's id (the seam pattern, docs/module-split.md).
//
// Having no item to apply to is a reachable state, not a bug: the setup-finished read
// (slice 155) can land while the restart flow is awaiting its dialog or its POST, and a
// read that returned an empty list retires the item on a fresher truth than the flow
// holds. A retired surface stays retired.
function applyWarningPresentation(presentation) {
  if (!warningItem) {
    return;
  }
  warningItem.text = presentation.text;
  warningItem.tooltip = presentation.tooltip;
  warningItem.backgroundColor = presentation.backgroundColorId
    ? new vscode.ThemeColor(presentation.backgroundColorId)
    : undefined;
}

// Stand the surface up: the command, the item, and the notification that tells the
// operator rather than leaving them to notice a status-bar item appear. It runs once
// per surface — a read that finds an item already standing rebuilds it instead, so a
// second notification is never fired for issues already announced.
function standUpWarningSurface(context, presentation) {
  if (!warningCommand) {
    warningCommand = vscode.commands.registerCommand(WARNINGS_COMMAND, () =>
      runWarningFlow(context)
    );
    context.subscriptions.push(warningCommand);
  }

  warningItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 0);
  warningItem.name = 'KubeCoder Environment Warnings';
  warningItem.command = WARNINGS_COMMAND;
  applyWarningPresentation(presentation);
  warningItem.show();
  context.subscriptions.push(warningItem);

  // The notification fires with the surface it announces and nowhere else — never on a
  // rebuild. Its thenable resolves once, to the pressed item, and carries no handle to
  // the shown message — which is why the in-flight restart state lives on the
  // status-bar item, a surface that outlives this notification's dismissal.
  //
  // The chain is not awaited, so it is detached from the wrapper around the read that
  // got here: followNotification owns both of the thenable's arms, which is what keeps a
  // rejecting host thenable off the unhandled-rejection path and puts the handler under
  // `node --test`.
  const notification = buildNotification(lastEnvironment.issues);
  followNotification(
    vscode.window.showWarningMessage(notification.message, notification.button),
    notification,
    () => runWarningFlow(context),
    (err) => {
      log('warning notification failed: ' + (err && err.message ? err.message : err));
    }
  );
}

// Apply the last-read environment to the surface — the one place that decides what an
// issues read produces. An empty list is the single decider for "no surface": nothing
// is built for it at activation and a standing item is retired on it. Otherwise the
// surface is rebuilt in place when one stands, and stood up from nothing when none
// does, whichever read this is.
function presentIssues(context) {
  const presentation = warningPresentation(lastEnvironment);
  if (!presentation) {
    if (warningItem) {
      warningItem.dispose();
      warningItem = null;
    }
    return;
  }
  if (warningItem) {
    applyWarningPresentation(presentation);
    return;
  }
  standUpWarningSurface(context, presentation);
}

// One issues read, applied. `ok` is the only outcome that touches the surface: a failed
// read is not an empty list, so a standing (possibly stale) presentation is kept and
// the cause is logged under the name of the read that took it — the post-restart one in
// particular is expected to fail, an accepted restart being the teardown of the pod this
// window is attached to, and the new pod's own activation read rebuilds the surface.
async function readAndPresentIssues(context, label) {
  const read = await fetchEnvironment(controllerConfig);
  if (read.outcome !== 'ok') {
    log(label + ' failed: ' + failureCause(read));
    return;
  }
  lastEnvironment = read.body;
  presentIssues(context);
}

// Run one read after whatever is already queued, so a read issued later can never be
// overwritten by an older snapshot answering after it.
function afterPendingSurfaceReads(work) {
  const done = surfaceReads.then(work);
  // Every caller reports its own failure, and the queue must not carry a rejection
  // forward into the next read.
  surfaceReads = done.catch(() => {});
  return done;
}

// One pass of the ruled one-dialog restart flow (slice 152, R7). Both entry points —
// the item's click and the startup notification's Restart button — land here and
// nowhere else, and neither restarts on its own: the dialog always comes first. A
// dismissed dialog fires nothing, and there is nothing to re-read for, because nothing
// ran.
async function warningFlowOnce(context) {
  const dialog = buildRestartDialog(lastEnvironment);
  const choice = await vscode.window.showWarningMessage(
    dialog.message,
    { modal: true, detail: dialog.detail },
    ...dialog.buttons
  );
  if (!restartConfirmed(choice)) {
    return;
  }

  applyWarningPresentation(restartingPresentation());
  const outcome = await requestRestart(controllerConfig);
  // The restart ended: afterRestartOutcome hands the warning presentation back on both
  // branches, so neither can leave the item spinning.
  const step = afterRestartOutcome(outcome, lastEnvironment);
  applyWarningPresentation(step.presentation);

  if (step.action === 'report-failure') {
    // The refusal reaches the dev in full — title and detail — while the pod they are
    // working in is still up, which is the whole point of validating before stopping.
    log('restart failed: ' + step.reason);
    vscode.window.showErrorMessage('KubeCoder restart failed: ' + step.reason);
    return;
  }
  // 'reread' — the restart was accepted. The item reverting to warning and keeping
  // standing is a correct post-restart state, not a failed restart: an issue the
  // restart did not clear is still an issue.
  await afterPendingSurfaceReads(() => readAndPresentIssues(context, 'post-restart re-read'));
}

// The single entry point behind the item's command and the notification's button.
// Once the item is retired the flow is over for good: the startup notification may
// still be on screen, and its Restart press must not resurrect a surface the re-read
// took down.
function runWarningFlow(context) {
  if (!warningItem) {
    return Promise.resolve();
  }
  if (warningFlowInFlight) {
    return warningFlowInFlight;
  }
  warningFlowInFlight = warningFlowOnce(context)
    .catch((err) => {
      log('restart flow failed: ' + (err && err.message ? err.message : err));
    })
    .finally(() => {
      warningFlowInFlight = null;
    });
  return warningFlowInFlight;
}

// F1 → "KubeCoder: Stop Environment" (slice 152, R4). The host half of the palette's
// one lifecycle entry: the modal, the POST and the report. Its copy, its button and the
// Cancel/Escape mapping are lib/commands.js's, so what is left here needs a host.
//
// The controller config is read at invocation, the way the project commands re-check
// their own precondition: this entry is registered unconditionally and must not depend
// on the warning surface having been built, or on there being any issue at all.
async function runStopCommand() {
  const configRead = readControllerConfig(process.env);
  if (configRead.outcome !== 'ok') {
    log('stop not issued: ' + configRead.reason);
    vscode.window.showErrorMessage('KubeCoder stop failed: ' + configRead.reason);
    return;
  }

  const dialog = buildStopDialog({
    name: readEnvName(ENV_NAME_DIR),
    envId: configRead.config.envId,
  });
  const choice = await vscode.window.showWarningMessage(
    dialog.message,
    { modal: true, detail: dialog.detail },
    ...dialog.buttons
  );
  if (!stopConfirmed(choice)) {
    return;
  }

  const outcome = await requestStop(configRead.config);
  if (outcome.outcome !== 'ok') {
    const cause = failureCause(outcome);
    log('stop failed: ' + cause);
    vscode.window.showErrorMessage('KubeCoder stop failed: ' + cause);
    return;
  }
  log('stop accepted, the environment is shutting down');
}

// Stand up the warning surface (slice 120 R1): the activation issues read, and the
// controller config every later read on this path uses. There is no schedule here — no
// timer, no poll, no watcher, no re-read loop; the only other read this extension takes
// on its own is the single one advisory setup finishing triggers (slice 155). Any
// failure logs its cause and builds no surface, leaving the restore, the SSE consumers
// and the window title alone (EX-08) — and the missing-config report names variables,
// never the token's value.
async function setupWarningSurface(context) {
  const configRead = readControllerConfig(process.env);
  if (configRead.outcome !== 'ok') {
    log('warning surface not built: ' + configRead.reason);
    return;
  }
  controllerConfig = configRead.config;
  await readAndPresentIssues(context, 'warning surface not built, issues read');
}

// The one further read (slice 155, R1). A window that activated while advisory setup
// was still running found no issues and built nothing — the reported case, the tunnel
// it connects through being a gating step of seconds while the failing step ran for
// minutes. The worker's setup-progress level says when that sequence left `running`,
// and it flips only once the controller has been served the sequence's final status, so
// this read finds whatever the sequence produced already projected: no wait, no retry,
// and no second read if it finds nothing.
//
// A pod that never handed this window a controller config reads nothing: the three
// variables are baked into the pod, so the state that stopped the activation read is
// the state this read would find.
function readIssuesOnSetupFinished(context) {
  if (!controllerConfig) {
    log('advisory setup finished, no issues read: the controller is not configured for this pod');
    return Promise.resolve();
  }
  return readAndPresentIssues(context, 'setup-finished read');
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

  // F1 → "KubeCoder: Start Claude Session". Registered unconditionally and synchronous:
  // it runs long after activation, so a failure to create the terminal surfaces to the
  // operator as the command's own error rather than being swallowed here.
  context.subscriptions.push(
    vscode.commands.registerCommand(START_SESSION_COMMAND, () =>
      // A fresh launch id per press: it identifies the ONE panel this invocation opens,
      // so two presses in this window must not share one.
      runLaunchedCommand(startSessionCommand(process.env, mintLaunchId()))
    )
  );

  // F1 → "KubeCoder: Stop Environment". Registered unconditionally, like the entries
  // above: it reads its own precondition when invoked and asks before it acts.
  context.subscriptions.push(
    vscode.commands.registerCommand(STOP_COMMAND, () => runStopCommand())
  );

  // F1 → the six `kc project` entries. Registered unconditionally, like the session one:
  // each checks its own precondition when invoked, so there is no `when`-clause hiding, no
  // context key and no watcher. The returned promise is deliberately not caught — these
  // run long after activation, so a failure is the command's own error to report.
  for (const spec of PROJECT_COMMANDS) {
    context.subscriptions.push(
      vscode.commands.registerCommand(spec.id, () => runProjectCommand(spec))
    );
  }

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
        // A frame carrying a launch id this window minted is not a session to open: it
        // is the Start Claude Session panel running that `kc` naming the session its
        // picker landed on (slice 131, R2). Record it as that panel's identity — from
        // here it is one of openSessionNames, so a later restore dedupes against it
        // instead of opening a second panel and a second tmux client.
        if (isOwnLaunch(signal, launchedPanelIds())) {
          launchedSessionNames.set(signal.launchId, signal.name);
          log('session ' + signal.name + ' recorded against launched panel ' + signal.launchId);
          return;
        }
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

  // Start the viewer-presence reporter (slice 108). While this window is connected it
  // claims the tmux clients behind its own panels; when the window goes away the reports
  // stop, and that silence is what lets the worker detach a phantom client instead of
  // leaving the session reporting itself connected to nobody. It is background work whose
  // only consequence is a state change in the worker, which is what D095 admits —
  // reporting carrying no operator-visible action of its own (docs/conventions.md).
  viewerReporter = startViewerReporter({
    host: SESSIONS_HOST,
    port: SESSIONS_PORT,
    path: VIEWERS_PATH,
    timeoutMs: SESSIONS_TIMEOUT_MS,
    collect: collectViewerPanels,
  });
  context.subscriptions.push({
    dispose() {
      if (viewerReporter) {
        viewerReporter.stop();
        viewerReporter = null;
      }
    },
  });

  // The two events that move the claimed set, so a panel is claimed (and a closed one
  // dropped) without waiting out a heartbeat. Registered as disposables so a reload does
  // not leak the subscription, like the consumer above.
  context.subscriptions.push(
    vscode.window.onDidOpenTerminal(() => reportViewers()),
    vscode.window.onDidCloseTerminal(() => reportViewers())
  );

  // The environment warning surface (slice 120): its activation issues read, wrapped
  // like the restore so no failure on this path can fail activation (EX-08).
  afterPendingSurfaceReads(() => setupWarningSurface(context)).catch((err) => {
    log('warning surface failed: ' + (err && err.message ? err.message : err));
  });

  // The setup-progress consumer (slice 155): the worker tells this window when the
  // advisory setup sequence left `running`, which is what a window that activated while
  // setup was still running has no other way to learn. Exactly one read hangs off it —
  // the consumer fires once and stops itself — so this is a moment, not a schedule.
  setupConsumer = startSetupProgressConsumer({
    host: SESSIONS_HOST,
    port: SESSIONS_PORT,
    path: SETUP_EVENTS_PATH,
    onFinished: () => {
      log('advisory setup finished, reading this environment\'s issues');
      afterPendingSurfaceReads(() => readIssuesOnSetupFinished(context)).catch((err) => {
        log('warning surface failed: ' + (err && err.message ? err.message : err));
      });
    },
  });
  context.subscriptions.push({
    dispose() {
      if (setupConsumer) {
        setupConsumer.stop();
        setupConsumer = null;
      }
    },
  });

  // Last, and returned: the only part of activation allowed to fail it (see
  // establishWindowTitle). Everything above is wired by the time this can reject.
  return establishWindowTitle(context);
}

function deactivate() {
  // Belt-and-braces with the context.subscriptions disposables above: if the host
  // calls deactivate without disposing subscriptions, still stop the long-lived
  // loops this activation started.
  if (openConsumer) {
    openConsumer.stop();
    openConsumer = null;
  }
  if (viewerReporter) {
    viewerReporter.stop();
    viewerReporter = null;
  }
  if (setupConsumer) {
    setupConsumer.stop();
    setupConsumer = null;
  }
}

module.exports = { activate, deactivate };
