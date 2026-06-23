'use strict';

// Pure, vscode-free construction of the createTerminal options object for a
// session panel (slice 037). It takes plain inputs — the panel descriptor from
// lib/plan.js and the already-constructed icon value — and returns the plain
// options object handed to vscode.window.createTerminal. It imports nothing and
// performs no I/O, so the persistence opt-out is unit-assertable under
// `node --test` with no live VS Code host.
//
// isTransient: true opts the terminal out of VS Code's terminal persistence, so
// VS Code does not revive it as a dead shell across a window reload / close+reopen
// (EX-09). The extension is then the sole opener of session panels: it re-opens
// exactly the currently-live sessions, freshly attached, by construction.
//
// The icon is constructed on the extension.js side (the only module allowed to
// import `vscode`) and passed in as iconPath, so this module stays vscode-free.
function buildTerminalOptions(panel, iconPath) {
  return {
    name: panel.name,
    cwd: panel.cwd,
    iconPath,
    isTransient: true,
  };
}

module.exports = { buildTerminalOptions };
