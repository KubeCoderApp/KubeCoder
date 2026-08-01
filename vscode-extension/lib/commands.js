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

// isTransient: true keeps VS Code from reviving the panel across a window reload. A
// revived one would carry none of the injected identity the restore loop's dedup keys
// on, so a panel holding an attach would come back beside the fresh panel the restore
// opens for the same session — the double-open the identity exists to prevent.
//
// No `name`: the tab is free to render the live OSC title once Claude is attached, the
// same reason buildTerminalOptions passes none.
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
