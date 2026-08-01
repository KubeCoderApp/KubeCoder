'use strict';

// The vscode-free half of the palette command surface (slice 107, R4 and R5): which
// command a palette entry runs, the directory it runs in, and the createTerminal
// options that host it. Plain data in, plain data out — unit-assertable with no VS Code
// host. The `kc project` verbs' precondition and its create-offer live next door in
// lib/project.js, which is the half that touches the filesystem.
//
// A command panel takes the terminal, exactly as a session panel does: the command is
// the panel's OWN process (shellPath/shellArgs), never a line typed into a shell, so
// the panel dies with the command rather than dropping the operator at a prompt
// (docs/panel-lifecycle.md). That is the operator's ruling, and it costs the readable
// tail of a failed run — a panel whose process exited is gone, with its output.
//
// The two kinds of panel now differ in exactly one thing that matters: a session panel
// carries an injected identity and this one carries none (buildCommandTerminalOptions).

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

// `--attach` suppresses the open-session emit and attaches in place, so the panel this
// command opens IS the session. `--omit-current-folder` leaves the work root itself off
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

function resolveWorkRoot(env) {
  const root = env ? env[WORK_ROOT_ENV_VAR] : undefined;
  return typeof root === 'string' && root.length > 0 ? root : DEFAULT_WORK_ROOT;
}

function startSessionCommand(env) {
  return {
    cwd: resolveWorkRoot(env),
    shellPath: KC_EXECUTABLE,
    shellArgs: START_SESSION_ARGS.slice(),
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

// The bare verb and nothing else: no `--project` selection (the palette has no way to ask
// for one) and no `-v`. The working directory is the terminal's, as it is for the session
// command — `kc project` resolves its manifest relative to the process cwd with no upward
// tree-walk, so the cwd IS the repo selection.
function projectCommand(verb, repoDir) {
  return {
    cwd: repoDir,
    shellPath: KC_EXECUTABLE,
    shellArgs: ['project', verb],
  };
}

// What the log line says a panel is running. Display only — nothing executes this string,
// which is the whole point of carrying an argv vector, so it is free to be plain.
function describeCommand(spec) {
  return [spec.shellPath].concat(spec.shellArgs).join(' ');
}

// shellPath/shellArgs make the command the panel's own process: no shell is created, so
// nothing is typed anywhere, nothing reaches ~/.bash_history, and the panel closes when
// the command exits. It is buildTerminalOptions' launch model (lib/terminal.js), reached
// from a different descriptor.
//
// isTransient: true keeps VS Code from reviving the panel as a dead shell across a
// window reload — the same opt-out session panels take (EX-09).
//
// No `name`: the tab is free to render the live OSC title once Claude is attached, the
// same reason buildTerminalOptions passes none.
//
// No `env`, and that has a cost: the picker decides which session `kc` starts and
// `--attach` emits nothing back, so there is no name to inject and a session attached
// in this panel is invisible to the restore loop's double-open guard. Running
// `KubeCoder: Restore Session Terminals` afterwards opens a second panel on it, and a
// second tmux client with it. Closing that needs a mechanism the extension does not
// have today; the emit suppression does not close it, because the restore path
// enumerates GET /local/sessions rather than running on signals.
//
// strictEnv is deliberately NOT set here either — see lib/terminal.js for what setting
// it would silently undo (the window-id injected through the extension's
// EnvironmentVariableCollection).
function buildCommandTerminalOptions(spec, iconPath) {
  return {
    cwd: spec.cwd,
    shellPath: spec.shellPath,
    shellArgs: spec.shellArgs,
    iconPath,
    isTransient: true,
  };
}

module.exports = {
  startSessionCommand,
  projectCommand,
  buildCommandTerminalOptions,
  describeCommand,
  resolveWorkRoot,
  PROJECT_COMMANDS,
  START_SESSION_COMMAND,
  START_SESSION_ARGS,
  KC_EXECUTABLE,
  WORK_ROOT_ENV_VAR,
  DEFAULT_WORK_ROOT,
};
