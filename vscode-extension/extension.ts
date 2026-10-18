// Thin vscode-aware wiring for the session-restore extension (slice 034, 047, 071)
// and the environment warning surface (slice 120, slice 164).
//
// This is the only module that imports `vscode`; all decision logic lives in the
// pure lib/plan.ts, lib/title.ts and lib/warnings.ts, the one-shot HTTP read in
// lib/sessions.ts, the two long-lived SSE consumers in lib/events.ts, the
// viewer-presence reporter in lib/viewers.ts, the env-name seed read in lib/envname.ts,
// the controller surface-① client in lib/controller.ts, and the palette commands' shape
// and precondition in lib/commands.ts and lib/project.ts. On activation it runs the
// restore once, registers the palette commands, starts the open-session consumer so
// sessions created after startup open immediately, starts the viewer reporter so the
// worker can tell a live panel from a phantom tmux client, subscribes to the
// controller's pushed environment state so the warning surface and the window title say
// what the environment reports NOW rather than what it reported at activation, and
// contributes the window-title variables. Both the restore loop and the SSE handler open
// panels through the single openPanel helper.
//
// It never throws on activation (EX-08) with exactly one deliberate, documented
// exception: the registerWindowTitleVariable calls at the end of activate are
// unguarded — see establishWindowTitle.
//
// Every VALUE import below emits a bare `require` of the literal specifier it names
// (esModuleInterop is off, tsconfig.json), which is what the test harness intercepts:
// it keys on this file's resolved filename and on five of these strings verbatim
// (test/support/harness.ts:352, :411-453). The `import type` lines emit nothing at all,
// so each of the five seam specifiers has to keep at least one value binding. Renaming
// one of the five, dropping its last value import, or wrapping its require disables that
// seam silently.

import * as vscode from 'vscode';
import { fetchSessions } from './lib/sessions';
import { startOpenSessionConsumer, startEnvStateConsumer } from './lib/events';
import type { EnvironmentFrame, SseConsumer } from './lib/events';
import { startViewerReporter } from './lib/viewers';
import type { ViewerPanel, ViewerReporter } from './lib/viewers';
import {
  planRestore,
  planOpen,
  planAttach,
  acceptsSignal,
  isOwnLaunch,
  isWellFormed,
} from './lib/plan';
import type { PanelDescriptor } from './lib/plan';
import { buildTerminalOptions, sessionNameOfTerminal } from './lib/terminal';
import {
  startSessionCommand,
  buildStopDialog,
  stopConfirmed,
  buildRestartCommandDialog,
  restartCommandConfirmed,
  projectTask,
  buildLaunchedCommandOptions,
  buildProjectTaskPresentation,
  launchIdOfTerminal,
  describeCommand,
  resolveWorkRoot,
  PROJECT_COMMANDS,
  START_SESSION_COMMAND,
  STOP_COMMAND,
  RESTART_COMMAND,
  OPEN_SESSION_PANEL_COMMAND,
} from './lib/commands';
import type { LaunchedCommandSpec, ProjectCommandSpec, ProjectTaskSpec } from './lib/commands';
import {
  planProjectCommand,
  followManifestOffer,
  missingManifestReport,
  unresolvedReport,
  writeFailureMessage,
} from './lib/project';
import { mintWindowId, mintLaunchId, declaredEventsPath } from './lib/window';
import { composeWindowTitle, composeEnvironmentName } from './lib/title';
import type { WindowTitleInputs } from './lib/title';
import { readEnvName, ENV_NAME_DIR } from './lib/envname';
import {
  readControllerConfig,
  openEnvStateRequest,
  requestRestart,
  requestStop,
} from './lib/controller';
import type { ControllerConfig } from './lib/controller';
import {
  itemPresentation,
  restartingPresentation,
  buildNotification,
  followNotification,
  buildRestartDialog,
  restartConfirmed,
  failureCause,
} from './lib/warnings';
import type { IssueNotification, ItemPresentation } from './lib/warnings';

const SESSIONS_HOST = '127.0.0.1';
const SESSIONS_PORT = 44556;
const SESSIONS_PATH = '/local/sessions';
const SESSIONS_EVENTS_PATH = '/local/sessions/events';
const VIEWERS_PATH = '/local/viewers';
const SESSIONS_TIMEOUT_MS = 1500;

// The context key the viewer reporter's window probe sets. No `when` clause reads it, and
// it is always set to the same value, so the probe changes nothing the workbench shows.
const WINDOW_PROBE_CONTEXT_KEY = 'kubecoder.windowProbe';

// The env var carrying this window's id into the terminals it creates, read back by
// `kc` and put on the open-session signal (KUBECODER_ prefix per D106).
const WINDOW_ID_ENV_VAR = 'KUBECODER_VSCODE_WINDOW_ID';

// The two window-title variables this extension contributes (D175), the context keys
// their values are plumbed through, and the workbench command that binds a name to a
// key. A registered name is exactly what the operator writes between ${ and } — no
// prefix is added — and custom variables share the built-in namespace, so neither name
// may collide with a built-in. ${kubecoderRootName} is a complete replacement for the
// built-in ${rootName}; ${kubecoderEnvironmentName} stands beside it as an alternative
// carrying the environment's name alone (slice 174, R2).
const TITLE_VARIABLE = 'kubecoderRootName';
const TITLE_CONTEXT_KEY = 'kubecoder.rootName';
const ENV_NAME_VARIABLE = 'kubecoderEnvironmentName';
const ENV_NAME_CONTEXT_KEY = 'kubecoder.environmentName';
const REGISTER_TITLE_VARIABLE_COMMAND = 'registerWindowTitleVariable';

// The env var carrying this pod's env-id. Read once: it is baked into the pod spec, so it
// cannot change without a new pod — and a new pod is a new extension host.
const ENV_ID_ENV_VAR = 'KUBECODER_ENVIRONMENT_ID';

// The status-bar item's click target (slice 120). Deliberately NOT in package.json
// contributes, so the palette offers no manual entry point into THIS flow: the surface's
// only two entry points are the item itself and the startup notification's Restart
// button. The palette's own "KubeCoder: Restart Environment" is a different command with
// its own dialog, and it drives none of this surface's state.
const WARNINGS_COMMAND = 'kubecoder.environmentWarnings';

let output: vscode.OutputChannel | null = null;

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
const launchedSessionNames = new Map<string, string>();

// The long-lived open-session SSE consumer (slice 047). It is stored at module
// scope so deactivate can stop it even though it is also registered as a
// context.subscriptions disposable (C3); set back to null once stopped.
let openConsumer: SseConsumer | null = null;

// The viewer-presence reporter (slice 108), held at module scope for the same reason as
// the SSE consumer: deactivate stops its heartbeat even if the host never disposed the
// subscription. Set back to null once stopped.
let viewerReporter: ViewerReporter | null = null;

// runRestore() is serialized by a single module-level in-flight guard so two
// near-simultaneous invocations (the onStartupFinished re-fire on a window reload
// racing the manual kubecoder.restoreSessions command) cannot interleave their
// window.terminals snapshot and createTerminal calls and double-open a panel
// (every createTerminal returns a new terminal; the host coalesces nothing).
// It serializes runs; the injected identity is what provides the compare.
// REQ-18 / EX-06.
let inFlight: Promise<void> | null = null;

// The warning surface's state (slice 120, slice 164). Every pushed frame sets the
// environment; the item is disposed and nulled again on a frame that yields no
// presentation at all.
let controllerConfig: ControllerConfig | null = null;
let lastEnvironment: EnvironmentFrame | null = null;
let warningItem: vscode.StatusBarItem | null = null;

// True for exactly as long as the item stands on a non-empty issue list — which is what
// has been announced to the operator, and the one state the restart flow may run in.
// The item can also stand on a running setup with nothing wrong (slice 164), and that
// carries neither: no notification fires for it, and it is not an entry into the flow.
let issuesStanding = false;

// The command behind the item and the notification's button, registered with the first
// surface this activation stands up and kept for the life of the activation: a retired
// item leaves it registered, because re-registering the same id throws and runWarningFlow
// already refuses to run with no issue surface standing.
let warningCommand: vscode.Disposable | null = null;

// The pushed-state consumer (slice 164), held at module scope like the two loops above
// so deactivate stops it even if the host never disposed the subscription.
let envStateConsumer: SseConsumer | null = null;

// True from the moment the restarting presentation is put on the item until the branch
// that terminates the flow takes it off again. The restart is THIS window's own act and
// its in-place state is window-local, so a frame arriving in that window — including the
// ones the restart itself causes — updates lastEnvironment and leaves the item alone;
// the terminating branch then presents the freshest state there is.
let restartInFlight = false;

// The restart flow's serialization, the same module-level in-flight pattern as
// runRestore: a second entry-point activation while a flow (dialog + restart) is under
// way awaits the running one rather than opening a second dialog over an in-flight
// restart, so the item can never show two overlapping states.
let warningFlowInFlight: Promise<void> | null = null;

// The window-title inputs that do not move, captured once at activation, and the value
// the title's context key currently carries — the shape empty and the title null until
// then. See captureWindowTitleInputs.
let windowShape: WindowTitleInputs = {};
let seededName = '';
let renderedTitle: string | null = null;

function log(message: string): void {
  if (output) {
    output.appendLine(message);
  } else {
    console.log('[kubecoder-session-restore] ' + message);
  }
}

// What a caught value says for itself. Every failure reported below is a rejection or a
// throw, so it arrives untyped and is narrowed here rather than at each site.
function causeOf(err: unknown): string {
  return err instanceof Error && err.message ? err.message : String(err);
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
function establishWindowId(context: vscode.ExtensionContext): string {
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
    log('window id mint/injection failed, this window opens every session: ' + causeOf(err));
    return '';
  }
}

// Contribute the two window-title variables — ${kubecoderRootName} (slice 071, R4 /
// D175) and ${kubecoderEnvironmentName} (slice 174, R2) — so the operator's own
// window.title template can put the environment's identity, or its name alone, in the
// title bar. The extension contributes the variables and nothing else: it writes no VS
// Code settings and owns no title format string.
//
// The value is plumbed through a context key rather than passed to the command: the
// command binds a variable NAME to a context KEY, and the workbench resolves the key on
// every render. That indirection is what makes live tracking work — re-setting the key
// re-renders the title with no window reload, which is how a `kc env rename` shows up.
// The rename reaches this window as a pushed environment record like any other change
// (slice 173), so the title's live source is the same stream the warning surface reads.

// The window-title inputs that never move, plus the seeded display name — captured
// synchronously at activation and BEFORE the pushed-state subscription starts, so the
// first frame has a title to render into.
//
// The shape is captured once because it cannot change: VS Code has no channel that would
// change the env-id under a running extension host, and the folder or workspace a window
// was opened on is its identity.
//
// The seed is this extension's ONE read of /run/kubecoder/env-name. It populates the
// first paint, before any frame has arrived, and it is the whole of the name for a pod
// that carries no controller config and so subscribes to nothing (EX-08): that window
// keeps the seeded name and stops tracking renames, the same degradation the warning
// surface already takes there.
function captureWindowTitleInputs(): void {
  const workspaceFile = vscode.workspace.workspaceFile;
  const folders = vscode.workspace.workspaceFolders;
  windowShape = {
    // `undefined` — not `[]` — in an empty window with nothing open.
    folderName: folders && folders.length > 0 ? folders[0].name : '',
    // `undefined` on a plain folder open; a Uri when a .code-workspace is open. Reduced
    // to plain data here so the composition stays vscode-free and unit-testable.
    workspaceFile: workspaceFile
      ? { scheme: workspaceFile.scheme, path: workspaceFile.path }
      : null,
    envId: process.env[ENV_ID_ENV_VAR],
  };
  seededName = readEnvName(ENV_NAME_DIR);
}

// The environment's display name as this window knows it now: the pushed record's own
// `name` once a frame has landed, the activation seed until then. The record is the live
// source — a rename lands a frame of its own — so it wins outright from the first frame
// on, and the seed is never re-read. `name` is null on the wire when the name is unset,
// which composes exactly as the seed's '' does: both variables fall back the same way.
function displayName(): string | null | undefined {
  return lastEnvironment ? lastEnvironment.name : seededName;
}

// Render both title variables from what the window knows now. Setting a context key IS
// the render: the workbench re-resolves the variable whenever the key it is bound to
// changes. One name feeds both variables — through composeWindowTitle and
// composeEnvironmentName alike — so the two can never disagree, and the memo below is
// gated on the composed TITLE alone: with the window's shape fixed for its whole life,
// the title moves if and only if the name does, so a title that holds means the
// environment name held with it, and a frame that leaves both composed values where they
// stand sets neither context key again.
function applyWindowTitle(): Promise<unknown> {
  const name = displayName();
  const title = composeWindowTitle({
    displayName: name,
    folderName: windowShape.folderName,
    workspaceFile: windowShape.workspaceFile,
    envId: windowShape.envId,
  });
  if (title === renderedTitle) {
    return Promise.resolve();
  }
  renderedTitle = title;
  const environmentName = composeEnvironmentName({ displayName: name, envId: windowShape.envId });
  log('window title ${' + TITLE_VARIABLE + '} = ' + title);
  log('window title ${' + ENV_NAME_VARIABLE + '} = ' + environmentName);
  return Promise.all([
    vscode.commands.executeCommand('setContext', TITLE_CONTEXT_KEY, title),
    vscode.commands.executeCommand('setContext', ENV_NAME_CONTEXT_KEY, environmentName),
  ]);
}

// The registerWindowTitleVariable calls are deliberately UNGUARDED (qa_log.md Q5). It is
// an undocumented workbench command with no API stability contract, first shipped in VS
// Code 1.93.0 (hence the engines floor), and the operator accepted that knowingly: if a
// future VS Code drops or renames it, activation must fail loudly rather than silently
// degrade to a default title. That is the one deliberate exception to this file's
// never-throw-on-activation posture, which is why this runs last and its promise is what
// activate returns — everything else is already wired by the time it can fail.
function establishWindowTitle(): Promise<unknown> {
  // Set both keys BEFORE registering either variable: an unset context key resolves to
  // the empty string rather than to a fallback, so registering first would render an
  // empty title segment until the first value landed.
  //
  // Registration is idempotent but permanent — the workbench dedupes by context key and
  // offers no unregister — so a re-activation is safe and there is deliberately no
  // teardown here pretending otherwise.
  return Promise.resolve(applyWindowTitle()).then(() =>
    Promise.all([
      vscode.commands.executeCommand(
        REGISTER_TITLE_VARIABLE_COMMAND,
        TITLE_VARIABLE,
        TITLE_CONTEXT_KEY
      ),
      vscode.commands.executeCommand(
        REGISTER_TITLE_VARIABLE_COMMAND,
        ENV_NAME_VARIABLE,
        ENV_NAME_CONTEXT_KEY
      ),
    ])
  );
}

// The session a panel this extension opened is attached to, and '' for every other
// terminal — the identity behind the double-open guard at every snapshot site. It comes
// from one of two places, never both:
//
//   - the name injected at create time and read back off the terminal's own env, which
//     survives the tab being retitled (lib/terminal.ts sessionNameOfTerminal). That is
//     every restore/SSE panel, whose session is known before it is opened.
//   - the name recorded off the frame this panel's own `kc` emitted, keyed by the
//     launch id injected instead (slice 131, R2). That is the Start Claude Session
//     panel, whose session the picker inside it decides.
//
// Terminals this extension did not create carry neither and drop out here, so the
// operator's own shells can never be mistaken for session panels. Reading the recorded
// names off the LIVE terminal set is what retires a recording with its panel.
function openSessionName(terminal: vscode.Terminal): string {
  const injected = sessionNameOfTerminal(terminal);
  if (injected !== '') {
    return injected;
  }
  return launchedSessionNames.get(launchIdOfTerminal(terminal)) ?? '';
}

function openSessionNames(): string[] {
  return vscode.window.terminals
    .map((terminal) => openSessionName(terminal))
    .filter((name) => name !== '');
}

// The live panel a session is attached to, found on the SAME identity the double-open
// guard keys on, so the guard and a caller that wants the standing panel can never
// disagree about what is already open. The guard is what keeps at most one live panel
// per session name, so the first match is the only one.
function openSessionPanel(name: string): vscode.Terminal | undefined {
  return vscode.window.terminals.find((terminal) => openSessionName(terminal) === name);
}

// The launch ids of the panels Start Claude Session opened that are still open — the
// "did this window launch it, and is it still here" half of the frame read.
function launchedPanelIds(): string[] {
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
// a panel whose process never reported may never settle it, which lib/viewers.ts bounds
// and isolates so one such panel drops out instead of silencing the whole window.
//
// The terminal object is the panel's identity across reports, and `read` is called at
// most once per panel: a session panel is transient (EX-09) and has exactly one process,
// so its `Terminal.processId` is one thenable that settles once — reading it again per
// heartbeat only piles reactions onto a panel that never answers.
function collectViewerPanels(): ViewerPanel[] {
  return vscode.window.terminals
    .filter(
      (terminal) => sessionNameOfTerminal(terminal) !== '' || launchIdOfTerminal(terminal) !== ''
    )
    .map((terminal) => ({ key: terminal, read: () => terminal.processId }));
}

// Report now rather than at the next heartbeat, on the two events that change the set.
function reportViewers(): void {
  if (viewerReporter) {
    viewerReporter.report();
  }
}

// The single create/attach/transient + dedup path, shared by the restore loop and
// the SSE open-on-event handler (C2) so there is literally one place that opens a
// session panel. It re-reads the live terminal set immediately before the create — a
// cheap complement to the restore loop's serialization that also covers any terminal
// the host opened between snapshot and create.
function openPanel(panel: PanelDescriptor): void {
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

// The desktop extension's attach (slice 181, R26/R27), routed here by VS Code across the
// window's two extension hosts: both extensions share one command registry per window, so a
// `ui` extension's executeCommand reaches this registration. It is the third caller of
// openPanel and adds no second way to open one.
//
// The caller names a SESSION and nothing else; the cwd is resolved off the worker's own
// localhost list here, so no caller can ask for a panel in a folder its session does not run
// in. A name that list does not carry as a running interactive session opens nothing and says
// so in this extension's output channel — the read behind it settles [] on every failure mode
// (lib/sessions.ts) and neither it nor this rejects.
//
// A session that already has a panel is answered with that panel: the press names one
// session in this window, so the standing panel is what it asked for. `show(false)` is
// the same host call the create path makes for a focusing descriptor — it reveals the
// terminal panel the operator may have hidden and focuses this panel within it.
//
// openPanel's other two callers keep the skip: an already-open panel is left where it is on
// those paths, so neither the restore loop nor the SSE path pulls a hidden terminal panel back
// open behind an async event for a session it already has. That is the skip branch alone —
// openPanel's CREATE still calls show(!takeFocus), so an SSE-driven open of a NEW panel does
// reveal the terminal panel, which is what open-session-events.md intends; EX-05 / C1 rule on
// the focus that create takes, not on revealing. So this reveal-on-attach lives on this path
// alone.
async function runOpenSessionPanel(name: unknown): Promise<void> {
  const sessions = await fetchSessions({
    host: SESSIONS_HOST,
    port: SESSIONS_PORT,
    path: SESSIONS_PATH,
    timeoutMs: SESSIONS_TIMEOUT_MS,
  });
  const panel = planAttach(name, sessions);
  if (panel === null) {
    log('no running interactive session named ' + String(name) + ' to attach');
    return;
  }
  const standing = openSessionPanel(panel.name);
  if (standing) {
    log('focusing already-open session panel ' + panel.name);
    standing.show(false);
    return;
  }
  openPanel(panel);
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
function runLaunchedCommand(spec: LaunchedCommandSpec): void {
  log('launching ' + describeCommand(spec) + ' in ' + spec.cwd);
  const terminal = vscode.window.createTerminal(
    buildLaunchedCommandOptions(spec, new vscode.ThemeIcon('sparkle'))
  );
  // The operator invoked the command, so the panel takes focus.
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
function runProjectTask(spec: ProjectTaskSpec): Thenable<vscode.TaskExecution> {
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
// configuring nothing: it is all comments (lib/project.ts EXAMPLE_MANIFEST).
//
// A manifest that appeared since the check is opened, not overwritten, so the 'exists'
// outcome joins 'created' here.
async function offerProjectManifest(repoDir: string, verb: string): Promise<void> {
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
async function runProjectCommand(spec: ProjectCommandSpec): Promise<vscode.TaskExecution | void> {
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

// Apply a lib/warnings.ts presentation to the standing item. The ThemeColor is
// constructed here because only this module may import vscode; the pure module hands
// back the colour's id (the seam pattern, docs/module-split.md).
//
// Having no item to apply to is a reachable state, not a bug: a pushed frame can retire
// the item while the restart flow is awaiting its dialog, on a fresher truth than the
// flow holds.
function applyWarningPresentation(presentation: ItemPresentation): void {
  if (!warningItem) {
    return;
  }
  warningItem.text = presentation.text;
  warningItem.tooltip = presentation.tooltip;
  warningItem.backgroundColor = presentation.backgroundColorId
    ? new vscode.ThemeColor(presentation.backgroundColorId)
    : undefined;
}

// Build the item and, with it, the command behind its click. The registration is made
// once per activation and kept: re-registering the same id throws, and a retired item
// leaves it standing for the next one.
function buildWarningItem(
  context: vscode.ExtensionContext,
  presentation: ItemPresentation
): void {
  if (!warningCommand) {
    warningCommand = vscode.commands.registerCommand(WARNINGS_COMMAND, () =>
      runWarningFlow(context)
    );
    context.subscriptions.push(warningCommand);
  }

  warningItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 0);
  warningItem.name = 'KubeCoder Environment';
  warningItem.command = WARNINGS_COMMAND;
  applyWarningPresentation(presentation);
  warningItem.show();
  context.subscriptions.push(warningItem);
}

// Tell the operator, rather than leaving them to notice a status-bar item appear. It
// fires once per issue surface — the item standing on the same list, or on a longer one,
// announces nothing further, so issues already announced are not announced twice.
//
// Its thenable resolves once, to the pressed item, and carries no handle to the shown
// message — which is why the in-flight restart state lives on the status-bar item, a
// surface that outlives this notification's dismissal.
//
// The chain is not awaited, so it is detached from the wrapper around the frame that got
// here: followNotification owns both of the thenable's arms, which is what keeps a
// rejecting host thenable off the unhandled-rejection path and puts the handler under
// `node --test`.
function announceIssues(
  context: vscode.ExtensionContext,
  notification: IssueNotification
): void {
  followNotification(
    vscode.window.showWarningMessage(notification.message, notification.button),
    notification,
    () => runWarningFlow(context),
    (err) => {
      log('warning notification failed: ' + causeOf(err));
    }
  );
}

// Apply the last pushed environment to the surface — the one place that decides what a
// frame produces. lib/warnings.ts decides what the item shows and whether one stands at
// all; a frame that yields nothing retires a standing item, and one that yields a
// presentation rebuilds the item in place when it stands and builds it from nothing when
// it does not. A window that has taken no frame at all presents nothing for the same
// reason and by the same branch: this function is the item's only builder, so there is
// nothing standing for it to retire.
//
// The issue list is tracked in its own right rather than read off the item, because the
// item now also stands for a running setup: issues arriving under a setup spinner rebuild
// the item without standing one up, and must still be announced.
function presentSurface(context: vscode.ExtensionContext): void {
  const environment = lastEnvironment;
  const presentation = environment && itemPresentation(environment);
  if (!environment || !presentation) {
    if (warningItem) {
      warningItem.dispose();
      warningItem = null;
    }
    issuesStanding = false;
    return;
  }
  if (warningItem) {
    applyWarningPresentation(presentation);
  } else {
    buildWarningItem(context, presentation);
  }
  // A null notification IS the empty issue list — lib/warnings.ts owns both the copy and
  // the emptiness test, so the two say the same thing by construction.
  const notification = buildNotification(environment.issues);
  if (!notification) {
    issuesStanding = false;
    return;
  }
  if (!issuesStanding) {
    issuesStanding = true;
    announceIssues(context, notification);
  }
}

// One pushed environment, applied. The frames are ordered on one connection, so the
// last frame delivered is the last one applied and there is nothing to serialize. A
// dropped stream delivers nothing at all, which is why a disconnect cannot be read as an
// empty issue list: the window keeps what it last knew until the next frame.
function presentPushedEnvironment(
  context: vscode.ExtensionContext,
  env: EnvironmentFrame
): void {
  lastEnvironment = env;
  // The title tracks the name on every frame, a frame landing mid-restart included: the
  // restart guard holds the warning ITEM's in-place state, and the name is no part of it.
  applyWindowTitle();
  if (restartInFlight) {
    return;
  }
  presentSurface(context);
}

// One pass of the ruled one-dialog restart flow (slice 152, R7). Both entry points —
// the item's click and the startup notification's Restart button — land here and
// nowhere else, and neither restarts on its own: the dialog always comes first. A
// dismissed dialog fires nothing and changes nothing on screen, because nothing ran.
//
// The environment the dialog quotes and the controller the POST goes to are read by
// runWarningFlow, which is what establishes that the flow may run at all; the state
// AFTER the restart is read here, off the module, because that is the part that moved.
async function warningFlowOnce(
  context: vscode.ExtensionContext,
  environment: EnvironmentFrame,
  config: ControllerConfig
): Promise<void> {
  const dialog = buildRestartDialog(environment);
  const choice = await vscode.window.showWarningMessage(
    dialog.message,
    { modal: true, detail: dialog.detail },
    ...dialog.buttons
  );
  if (!restartConfirmed(choice)) {
    return;
  }

  // Set after the presentation lands, so the flag cannot outlive a host call that
  // failed to apply it: past this point the only statement before it is cleared again is
  // a call that never rejects.
  applyWarningPresentation(restartingPresentation());
  restartInFlight = true;
  const outcome = await requestRestart(config);
  // The restart ended. Presenting the last pushed environment is what takes the item out
  // of the restarting state on EVERY branch, refusals included, and it is the freshest
  // state there is: the frames the restart itself caused arrived while the flow held the
  // item. An item still standing on the issues it started with is a correct outcome, not
  // a failed restart — an issue the restart did not clear is still an issue.
  restartInFlight = false;
  presentSurface(context);

  if (outcome.outcome !== 'ok') {
    // The refusal reaches the dev in full — title and detail — while the pod they are
    // working in is still up, which is the whole point of validating before stopping.
    const cause = failureCause(outcome);
    log('restart failed: ' + cause);
    vscode.window.showErrorMessage('KubeCoder restart failed: ' + cause);
  }
}

// The single entry point behind the item's command and the notification's button.
// Once the issue surface is retired the flow is over for good: the startup notification
// may still be on screen, and its Restart press must not resurrect a surface a later
// frame took down. An item left standing on a running setup is not that surface — there
// is no issue list to quote, so the dialog has nothing to say and nothing to act on.
//
// A standing issue surface is a pushed frame's, and only a pod that read its controller
// config subscribes to one — so refusing without both is the same refusal, stated over
// the two values the flow needs rather than over the flag alone.
function runWarningFlow(context: vscode.ExtensionContext): Promise<void> {
  const environment = lastEnvironment;
  const config = controllerConfig;
  if (!issuesStanding || !environment || !config) {
    return Promise.resolve();
  }
  if (warningFlowInFlight) {
    return warningFlowInFlight;
  }
  warningFlowInFlight = warningFlowOnce(context, environment, config)
    .catch((err: unknown) => {
      log('restart flow failed: ' + causeOf(err));
    })
    .finally(() => {
      warningFlowInFlight = null;
    });
  return warningFlowInFlight;
}

// F1 → "KubeCoder: Stop Environment" (slice 152, R4). The host half of one of the
// palette's two lifecycle entries: the modal, the POST and the report. Its copy, its
// button and the Cancel/Escape mapping are lib/commands.ts's, so what is left here needs
// a host.
//
// The controller config is read at invocation, the way the project commands re-check
// their own precondition: this entry is registered unconditionally and must not depend
// on the warning surface having been built, or on there being any issue at all.
async function runStopCommand(): Promise<void> {
  const configRead = readControllerConfig(process.env);
  if (configRead.outcome !== 'ok') {
    log('stop not issued: ' + configRead.reason);
    vscode.window.showErrorMessage('KubeCoder stop failed: ' + configRead.reason);
    return;
  }

  const dialog = buildStopDialog({
    name: displayName(),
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

// F1 → "KubeCoder: Restart Environment" (slice 174, R1). Stop's twin: the same
// invocation-time precondition read, the same modal-then-POST shape, the same report. It
// is a second entry rather than a way into the warning surface's flow, which refuses
// unless a standing issue list exists (runWarningFlow) — the palette entry has to act on
// a healthy environment too. It sets none of that surface's state: no restartInFlight, no
// restarting presentation, so a restart pressed here leaves the item saying what the
// environment last reported.
//
// Nothing here handles this window losing the pod it is attached to: the pod goes, the
// new pod's extension host activates on onStartupFinished and the session panels come
// back through the restore. That is what the dialog's copy warns about, and it is all
// that happens.
async function runRestartCommand(): Promise<void> {
  const configRead = readControllerConfig(process.env);
  if (configRead.outcome !== 'ok') {
    log('restart not issued: ' + configRead.reason);
    vscode.window.showErrorMessage('KubeCoder restart failed: ' + configRead.reason);
    return;
  }

  const dialog = buildRestartCommandDialog({
    name: displayName(),
    envId: configRead.config.envId,
  });
  const choice = await vscode.window.showWarningMessage(
    dialog.message,
    { modal: true, detail: dialog.detail },
    ...dialog.buttons
  );
  if (!restartCommandConfirmed(choice)) {
    return;
  }

  const outcome = await requestRestart(configRead.config);
  if (outcome.outcome !== 'ok') {
    // A restart validates before it mutates, so a refusal reaches the operator in full
    // while the pod they are working in is still up.
    const cause = failureCause(outcome);
    log('restart failed: ' + cause);
    vscode.window.showErrorMessage('KubeCoder restart failed: ' + cause);
    return;
  }
  log('restart accepted, the environment is restarting');
}

// Subscribe to the environment's pushed state (slice 164): one connection to the
// controller that carries the whole environment on connect and again on every change,
// and the controller config the restart flow calls on. This is the window's only state
// path — no read beside it, no timer, no poll, no re-read loop — so an entry landing on
// the issue list while this window is attached reaches it without a reattach.
//
// A pod missing any of the three variables subscribes to nothing and builds no surface,
// leaving the restore, the open-session consumer and the window title alone (EX-08); the
// report names the absent variables and never the token's value.
function subscribeEnvironmentState(context: vscode.ExtensionContext): void {
  const configRead = readControllerConfig(process.env);
  if (configRead.outcome !== 'ok') {
    log('environment state not subscribed: ' + configRead.reason);
    return;
  }
  // Held at module scope for the restart flow, which is entered from a command
  // registration that carries nothing, and closed over here for the reconnect: the
  // config is this pod's environment, read once because that is where it comes from.
  const config = configRead.config;
  controllerConfig = config;
  envStateConsumer = startEnvStateConsumer({
    openRequest: () => openEnvStateRequest(config),
    onEnvironment: (env) => {
      try {
        presentPushedEnvironment(context, env);
      } catch (err) {
        log('environment state frame failed: ' + causeOf(err));
      }
    },
  });
}

async function runRestoreOnce(): Promise<void> {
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
function runRestore(): Promise<void> {
  if (inFlight) {
    return inFlight;
  }
  inFlight = runRestoreOnce().finally(() => {
    inFlight = null;
  });
  return inFlight;
}

export function activate(context: vscode.ExtensionContext): Promise<unknown> {
  output = vscode.window.createOutputChannel('KubeCoder Session Restore');
  context.subscriptions.push(output);

  // Before anything that can create a terminal or subscribe: the id has to be in the
  // environment collection ahead of the restore loop's terminals, and it is what the
  // SSE consumer declares below.
  windowId = establishWindowId(context);

  // Before the pushed-state subscription below: the title's fixed inputs and its seeded
  // name, so the first frame to land has a title to render into.
  captureWindowTitleInputs();

  context.subscriptions.push(
    vscode.commands.registerCommand('kubecoder.restoreSessions', () =>
      // Mirror the activation catch so the on-demand command never surfaces an
      // unhandled rejection either (parity with the activation path below).
      runRestore().catch((err: unknown) => {
        log('restore failed: ' + causeOf(err));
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

  // The desktop extension's attach (slice 181, R27). Registered like the entries above and
  // disposed with them; it is contributed in package.json for its id and hidden from the
  // palette there, since it acts on the session its caller names and F1 supplies no argument.
  context.subscriptions.push(
    vscode.commands.registerCommand(OPEN_SESSION_PANEL_COMMAND, (name: unknown) =>
      runOpenSessionPanel(name)
    )
  );

  // F1 → "KubeCoder: Stop Environment" and "KubeCoder: Restart Environment". Registered
  // unconditionally, like the entries above: each reads its own precondition when invoked
  // and asks before it acts. Neither depends on the warning surface having been built.
  context.subscriptions.push(
    vscode.commands.registerCommand(STOP_COMMAND, () => runStopCommand())
  );
  context.subscriptions.push(
    vscode.commands.registerCommand(RESTART_COMMAND, () => runRestartCommand())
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
    .catch((err: unknown) => {
      log('restore failed on activation: ' + causeOf(err));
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
        //
        // The id is read out first because it is the recording's KEY, and the map is
        // keyed by what launchIdOfTerminal reads back off a live terminal: a string.
        // isOwnLaunch is the decider and answers false for a frame carrying none.
        const launchId = signal.launchId;
        if (launchId !== undefined && isOwnLaunch(signal, launchedPanelIds())) {
          launchedSessionNames.set(launchId, signal.name);
          log('session ' + signal.name + ' recorded against launched panel ' + launchId);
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
        // routing skip. lib/events.ts already rejects such frames before onSignal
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
        log('open-session signal failed: ' + causeOf(err));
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
  // leaving the session reporting itself connected to nobody. This extension host runs on
  // after its window is gone, so what stops the reports is `probe`: a command the renderer
  // executes, and the reports stop once the window has gone the answer horizon without
  // answering it. It is background work whose only consequence is a state change in the
  // worker, which is what D095 admits — reporting carrying no operator-visible action of
  // its own (docs/conventions.md).
  viewerReporter = startViewerReporter({
    host: SESSIONS_HOST,
    port: SESSIONS_PORT,
    path: VIEWERS_PATH,
    timeoutMs: SESSIONS_TIMEOUT_MS,
    collect: collectViewerPanels,
    probe: () => vscode.commands.executeCommand('setContext', WINDOW_PROBE_CONTEXT_KEY, true),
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

  // The environment warning surface (slice 120), driven by the controller's pushed
  // state (slice 164): the snapshot on connect is what stands it up, and every later
  // frame is what keeps it saying what the environment reports now.
  subscribeEnvironmentState(context);
  context.subscriptions.push({
    dispose() {
      if (envStateConsumer) {
        envStateConsumer.stop();
        envStateConsumer = null;
      }
    },
  });

  // Last, and returned: the only part of activation allowed to fail it (see
  // establishWindowTitle). Everything above is wired by the time this can reject.
  return establishWindowTitle();
}

export function deactivate(): void {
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
  if (envStateConsumer) {
    envStateConsumer.stop();
    envStateConsumer = null;
  }
}
