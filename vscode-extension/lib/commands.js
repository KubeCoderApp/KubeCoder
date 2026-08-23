'use strict';

// The vscode-free half of the palette command surface (slice 107, R4 and R5): which
// command a palette entry runs, the directory it runs in, and the createTerminal options
// or task fields that host it. Plain data in, plain data out — unit-assertable with no VS
// Code host. The `kc project` verbs' precondition and its create-offer live next door in
// lib/project.js, which is the half that touches the filesystem.
//
// The entries here split across the two launch models, and the split is the operator's
// ruling rather than a symmetry worth restoring:
//
//   - **Start Claude Session takes the terminal.** The command is the panel's OWN process
//     (shellPath/shellArgs), the same model as a session panel (docs/panel-lifecycle.md),
//     so leaving the session closes the tab instead of dropping the operator at a prompt
//     in a panel they did not ask for. That was the whole point of the entry.
//   - **The `kc project` verbs run as a VS Code task** (slice 131, R1), because a build's
//     output has to stay readable after it exits and a launched process takes its panel
//     and its output with it. A task terminal outlives its command, which is the whole
//     reason these verbs are tasks rather than panels.
//
// So the two shapes below are deliberately different: a launched descriptor carries
// shellPath + shellArgs and is handed to createTerminal, a task descriptor carries the
// operator's ruled task fields and is handed to vscode.tasks.executeTask. Neither is a
// fallback for the other.
//
// The two lifecycle verbs — Stop (slice 152) and Restart (slice 174) — run neither: each
// is a controller call, so what they contribute here is their modal's copy and the
// button→act mapping, and extension.js owns the calls themselves.

// The work root, read from the pod-spec env var rather than hard-coded: it is what the
// worker resolves (`worker/internal/config/config.go`), and the same default.
const WORK_ROOT_ENV_VAR = 'KUBECODER_WORK_ROOT';
const DEFAULT_WORK_ROOT = '/work';

// Registered in extension.js and contributed in package.json under this exact id; the
// two must agree or the palette entry resolves to nothing.
const START_SESSION_COMMAND = 'kubecoder.startSession';

// A bare name resolved off PATH, never an absolute path — the same choice, for the same
// reason, as the attach executable in lib/plan.js: the controller sets PATH as a pod-spec
// env entry leading with the worker mount root, so hard-coding that root here would add a
// use outside the one place that owns it (docs/panel-lifecycle.md).
const KC_EXECUTABLE = 'kc';

// `--attach` attaches in place instead of asking a window to open a panel, so the panel
// this command opens IS the session. It no longer suppresses the open-session emit here:
// the launch id injected below (slice 131, R2) turns that emit back on, and the frame it
// carries is how this panel reports which session its picker landed on.
// `--omit-current-folder` leaves the work root itself off
// the New tab — the panel runs standing in it, and the work root is not a repo anyone
// starts a session in. The working directory is the terminal's, never `--cwd` (the R4
// ruling): the flag would put a picker row back that the command deliberately drops.
//
// An argument VECTOR, not a line: it reaches the process as its own argv, so no shell
// word-splitting or quoting layer sits between this table and `kc`.
const START_SESSION_ARGS = Object.freeze([
  'session',
  '--ui',
  '--attach',
  '--omit-current-folder',
]);

// The env var carrying this panel's launch id into the `kc` it runs (slice 131, R2),
// which puts it on the open-session signal it emits. It is lib/terminal.js's
// KUBECODER_VSCODE_SESSION_NAME mechanism on the panel whose session name is not known
// until `kc` reports it: injected on create, read straight back off
// Terminal.creationOptions, and read by nothing else. The shared KUBECODER_VSCODE_
// prefix marks it as injected-by-this-extension (D106), like the window id's.
const LAUNCH_ID_ENV_VAR = 'KUBECODER_VSCODE_LAUNCH_ID';

function resolveWorkRoot(env) {
  const root = env ? env[WORK_ROOT_ENV_VAR] : undefined;
  return typeof root === 'string' && root.length > 0 ? root : DEFAULT_WORK_ROOT;
}

// `launchId` is minted per invocation by the caller (lib/window.js mintLaunchId) rather
// than here, so this stays a pure function of its inputs.
function startSessionCommand(env, launchId) {
  return {
    cwd: resolveWorkRoot(env),
    shellPath: KC_EXECUTABLE,
    shellArgs: START_SESSION_ARGS.slice(),
    launchId,
  };
}

// One palette entry per `kc project` verb (R5). `guarded` is the verb's own behaviour on
// an absent `.kubecoder/project.yaml`, not a policy choice here: the five execution and
// listing verbs exit 1 on it (projectcli.go RunVerb, introspect.go RunList), so the
// command reports the absent manifest itself and offers to create one. `info` is the one
// verb that reports that state on stdout and exits 0 (introspect.go RunInfo), so it runs
// ungated and says its own piece.
//
// Every id here is contributed in package.json under the same title; the two must agree
// or the palette entry resolves to nothing.
const PROJECT_COMMANDS = Object.freeze([
  { id: 'kubecoder.projectSetup', title: 'KubeCoder: Setup Project', verb: 'setup', guarded: true },
  { id: 'kubecoder.projectBuild', title: 'KubeCoder: Build Project', verb: 'build', guarded: true },
  { id: 'kubecoder.projectTest', title: 'KubeCoder: Test Project', verb: 'test', guarded: true },
  { id: 'kubecoder.projectLint', title: 'KubeCoder: Lint Project', verb: 'lint', guarded: true },
  {
    id: 'kubecoder.projectList',
    title: 'KubeCoder: List Project Components',
    verb: 'list',
    guarded: true,
  },
  { id: 'kubecoder.projectInfo', title: 'KubeCoder: Project Info', verb: 'info', guarded: false },
].map(Object.freeze));

// F1 → "KubeCoder: Stop Environment" (slice 152, R4). One of the two lifecycle verbs on
// the palette, and the only one that ends the pod for good — which is why it asks first
// (R5: the confirmation is VS Code's, and `kc env stop` has none).
//
// The copy and the button live here, with the id and title, so the whole decision is
// assertable with no host; extension.js owns the showWarningMessage call and the POST.
// The id is contributed in package.json under this exact title, like every entry above.
const STOP_COMMAND = 'kubecoder.stopEnvironment';
const STOP_COMMAND_TITLE = 'KubeCoder: Stop Environment';
const STOP_BUTTON = 'Stop';
const STOP_DIALOG_BUTTONS = Object.freeze([STOP_BUTTON]);

// `env` is the identity the caller holds, not a controller snapshot: the display name
// off /run/kubecoder/env-name (live, so a rename shows) and the pod's own env id as the
// fallback when no name is set — the same fallback the warning dialog's lead line takes.
function buildStopDialog(env) {
  return {
    message: 'Stop environment "' + (env.name || env.envId) + '"?',
    detail:
      "Stopping shuts the environment's pod down: this window loses its connection and " +
      'the sessions running in the pod end. The environment stays stopped until it is ' +
      'started again.\n\n' +
      'Cancel makes no change.',
    buttons: STOP_DIALOG_BUTTONS,
  };
}

// Only the Stop button stops; Cancel, Escape and a dismissal all fire nothing.
function stopConfirmed(choice) {
  return choice === STOP_BUTTON;
}

// F1 → "KubeCoder: Restart" (slice 174, R1). Stop's twin, shaped the same way and for
// the same reason: a controller call with a modal in front of it, its copy and button
// here and its POST in extension.js.
//
// It is a second entry rather than a way into the warning surface's restart flow, which
// refuses outright unless a standing issue list exists — a healthy environment is
// exactly when the operator reaches for this. Nothing here touches that flow's dialog,
// its in-flight guard or its status-bar state.
const RESTART_COMMAND = 'kubecoder.restartEnvironment';
const RESTART_COMMAND_TITLE = 'KubeCoder: Restart';
const RESTART_BUTTON = 'Restart';
const RESTART_DIALOG_BUTTONS = Object.freeze([RESTART_BUTTON]);

// `env` is the identity the caller holds, the same shape and the same fallback as
// buildStopDialog's: the display name off /run/kubecoder/env-name, the pod's own env id
// when no name is set.
function buildRestartCommandDialog(env) {
  return {
    message: 'Restart environment "' + (env.name || env.envId) + '"?',
    detail:
      "Restarting re-reads the environment's configuration and recreates its pod: this " +
      'window loses its connection and the sessions running in the pod end. An invalid ' +
      'configuration is refused with its error and the environment keeps running.\n\n' +
      'Cancel makes no change.',
    buttons: RESTART_DIALOG_BUTTONS,
  };
}

// Only the Restart button restarts; Cancel, Escape and a dismissal all fire nothing.
function restartCommandConfirmed(choice) {
  return choice === RESTART_BUTTON;
}

// The built-in `shell` task type, never a contributed one: no `taskDefinitions` block is
// contributed and no TaskProvider is registered, so these tasks exist for the duration of
// a run and nothing appears under "Tasks: Run Task".
const PROJECT_TASK_TYPE = 'shell';

// The Task constructor requires a source; it has no `tasks.json` counterpart. It is what
// the task UI prefixes the label with, so it names the extension rather than the verb.
const PROJECT_TASK_SOURCE = 'KubeCoder';

// The operator's ruled task definition as plain data, minus the two members that are
// `vscode` values (the presentation kinds — see the seam below).
//
// The bare verb and nothing else: no `--project` selection (the palette has no way to ask
// for one) and no `-v`. The working directory is the task's, as it is the terminal's for
// the session command — `kc project` resolves its manifest relative to the process cwd
// with no upward tree-walk, so the cwd IS the repo selection.
//
// The label doubles as the identity `panel: dedicated` keys terminal reuse on, so it has
// to differ per verb or a `test` run would land in the `build` verb's panel.
function projectTask(verb, repoDir) {
  const command = 'kc project ' + verb;
  return {
    label: command,
    type: PROJECT_TASK_TYPE,
    source: PROJECT_TASK_SOURCE,
    command,
    cwd: repoDir,
  };
}

// What the log line says a launched panel is running. Display only — nothing executes
// this string, which is the whole point of carrying an argv vector, so it is free to be
// plain.
function describeCommand(spec) {
  return [spec.shellPath].concat(spec.shellArgs).join(' ');
}

// The launched model, for Start Claude Session. shellPath/shellArgs make the command the
// panel's own process: no shell is created, so nothing is typed anywhere, nothing reaches
// ~/.bash_history, and the panel closes when the command exits. It is buildTerminalOptions'
// model (lib/terminal.js), reached from a different descriptor.
//
// isTransient: true keeps VS Code from reviving the panel as a dead shell across a
// window reload — the same opt-out session panels take (EX-09).
//
// No `name`: the tab is free to render the live OSC title once Claude is attached, the
// same reason buildTerminalOptions passes none.
//
// `env` carries the launch id and nothing else (slice 131, R2). There is no session
// name to inject — the picker inside the panel decides which session it lands on — so
// the id goes in instead, and the frame `kc` emits carrying it back is what gives this
// panel an identity for the double-open guard. Without it, running
// `KubeCoder: Restore Session Terminals` afterwards opened a second panel on the same
// session, and a second tmux client with it.
//
// The id is trusted as proof that the emitting `kc` IS this panel's process, so it must
// not reach one this extension did not launch: it rides the panel's own env block here,
// never the window-wide EnvironmentVariableCollection the window id uses, which would
// hand it to every terminal in the window.
//
// strictEnv is deliberately NOT set here either — see lib/terminal.js for what setting
// it would silently undo (the window-id injected through the extension's
// EnvironmentVariableCollection).
function buildLaunchedCommandOptions(spec, iconPath) {
  return {
    cwd: spec.cwd,
    shellPath: spec.shellPath,
    shellArgs: spec.shellArgs,
    iconPath,
    isTransient: true,
    env: { [LAUNCH_ID_ENV_VAR]: spec.launchId },
  };
}

// The read-back half of the identity above: the launch id of a panel this command
// opened, or '' for every other terminal — the same '' answer, for the same reason, as
// lib/terminal.js sessionNameOfTerminal.
//
// Reading it off the LIVE terminal set is what keeps a session name recorded through
// this channel only as live as its panel: a closed panel's id is in no live terminal,
// so nothing recorded against it is counted and no later frame is recorded against it.
function launchIdOfTerminal(terminal) {
  const options = terminal && terminal.creationOptions;
  const env = options && options.env;
  const id = env && env[LAUNCH_ID_ENV_VAR];
  return typeof id === 'string' ? id : '';
}

// The task model's other half, for the `kc project` verbs: the ruled presentation, with
// the two enum values passed in because only extension.js may construct them (the seam
// pattern, docs/module-split.md) — which keeps the whole shape assertable with no host.
//
// `panel: dedicated` gives each verb a terminal of its own that the next run of that verb
// reuses; `showReuseMessage: false` keeps the "Terminal will be reused" banner off the
// output the operator is reading.
function buildProjectTaskPresentation(panelKind, revealKind) {
  return {
    panel: panelKind,
    reveal: revealKind,
    focus: true,
    showReuseMessage: false,
  };
}

module.exports = {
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
  START_SESSION_ARGS,
  STOP_COMMAND,
  STOP_COMMAND_TITLE,
  STOP_BUTTON,
  RESTART_COMMAND,
  RESTART_COMMAND_TITLE,
  RESTART_BUTTON,
  LAUNCH_ID_ENV_VAR,
  KC_EXECUTABLE,
  WORK_ROOT_ENV_VAR,
  DEFAULT_WORK_ROOT,
};
