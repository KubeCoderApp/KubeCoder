'use strict';

// The vscode-free half of the palette command surface (slice 107, R4): which command
// line a palette entry runs, the directory it runs in, and the createTerminal options
// that host it. Plain data in, plain data out — unit-assertable with no VS Code host.
//
// A command panel is NOT a session panel. A session panel launches `kc session attach`
// as the terminal's own process and dies with it (docs/panel-lifecycle.md); a command
// panel is hosted by a shell that the line is sent into, so the panel survives the
// command exiting and its output stays readable — an operator who cancels out of the
// picker still sees what happened.

// The work root, read from the pod-spec env var rather than hard-coded: it is what the
// worker resolves (`worker/internal/config/config.go`), and the same default.
const WORK_ROOT_ENV_VAR = 'KUBECODER_WORK_ROOT';
const DEFAULT_WORK_ROOT = '/work';

// Registered in extension.js and contributed in package.json under this exact id; the
// two must agree or the palette entry resolves to nothing.
const START_SESSION_COMMAND = 'kubecoder.startSession';

// `--attach` suppresses the open-session emit and attaches in place, so the panel this
// command opens IS the session. `--omit-current-folder` leaves the work root itself off
// the New tab — the panel runs standing in it, and the work root is not a repo anyone
// starts a session in. The working directory is the terminal's, never `--cwd` (the R4
// ruling): the flag would put a picker row back that the command deliberately drops.
const START_SESSION_COMMAND_LINE = 'kc session --ui --attach --omit-current-folder';

function resolveWorkRoot(env) {
  const root = env ? env[WORK_ROOT_ENV_VAR] : undefined;
  return typeof root === 'string' && root.length > 0 ? root : DEFAULT_WORK_ROOT;
}

function startSessionCommand(env) {
  return {
    cwd: resolveWorkRoot(env),
    commandLine: START_SESSION_COMMAND_LINE,
  };
}

// isTransient: true keeps VS Code from reviving the panel as a dead shell across a
// window reload — the same opt-out session panels take (lib/terminal.js, EX-09).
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
function buildCommandTerminalOptions(spec, iconPath) {
  return {
    cwd: spec.cwd,
    iconPath,
    isTransient: true,
  };
}

module.exports = {
  startSessionCommand,
  buildCommandTerminalOptions,
  resolveWorkRoot,
  START_SESSION_COMMAND,
  START_SESSION_COMMAND_LINE,
  WORK_ROOT_ENV_VAR,
  DEFAULT_WORK_ROOT,
};
