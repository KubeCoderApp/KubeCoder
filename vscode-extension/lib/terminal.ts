// Pure, vscode-free construction of the createTerminal options object for a
// session panel (slice 037), and the read-back of the identity that object
// injects (slice 071, R5 step 1). It takes plain inputs — the panel descriptor
// from lib/plan.ts and the already-constructed icon value — and returns the plain
// options object handed to vscode.window.createTerminal. It imports nothing at
// runtime — both type imports below erase — and performs no I/O, so both halves are
// unit-assertable under `node --test` with no live VS Code host.
//
// isTransient: true opts the terminal out of VS Code's terminal persistence, so
// VS Code does not revive it as a dead shell across a window reload / close+reopen
// (EX-09). The extension is then the sole opener of session panels: it re-opens
// exactly the currently-live sessions, freshly attached, by construction.
//
// The icon is constructed on the extension.ts side (the only module allowed to
// import `vscode`) and passed in as iconPath, so this module stays vscode-free.

import type { Terminal, TerminalOptions, ThemeIcon } from 'vscode';

import type { PanelDescriptor } from './plan';

// The env var carrying the session name a panel is attached to. It is injected into
// the terminal's own environment on create and read straight back off
// Terminal.creationOptions — it exists solely to be the double-open guard's key.
//
// Why an injected value rather than the terminal's name: `Terminal.name` is a
// DISPLAY string. The typings document `TerminalOptions.name` as "A human-readable
// string which will be used to represent the terminal in the UI" and `Terminal.name`
// as "The name of the terminal" — neither promises it stays what this extension
// passed. It is what the tab shows, and the tab is not static: this builder passes no
// `name` at all, so the tab is free to render Claude Code's live OSC title, and a
// guard keyed on it would be keyed on a value the UI owns and Claude rewrites.
//
// `Terminal.creationOptions` is the opposite by construction — the typings call it
// "The object used to initialize the terminal", and point at this exact use: it is
// "useful for example to detecting ... when the terminal was not launched by this
// extension". It is the options AS PASSED, so nothing that retitles the tab later
// can move it, and the guard's correctness stops depending on runtime retitling
// behaviour this repo cannot assert at all.
//
// This is NOT the worker's KUBECODER_SESSION_NAME (`session.EnvVarSessionName`,
// worker/internal/session/session.go). That name is already owned and already read:
// the worker exports it into the tmux SESSION environment at launch so the
// SessionStart hook can key its report, and Claude expands it into the MCP
// session-name header. This one is the extension's, it is injected into the OUTER
// terminal, and it is a dedup key that nothing else reads — the KUBECODER_VSCODE_
// prefix it shares with KUBECODER_VSCODE_WINDOW_ID marks both as
// injected-by-this-extension and keeps the two names from reading as each other.
export const SESSION_NAME_ENV_VAR = 'KUBECODER_VSCODE_SESSION_NAME';

// `env` is layered OVER the inherited environment: strictEnv is deliberately NOT
// set. Setting it would make the terminal use this object EXACTLY as given and so
// suppress the window-id that slice 071 R1 injects through the extension's
// EnvironmentVariableCollection — silently undoing the routing for precisely the
// terminals this identity is added to. The default composes the two.
//
// Two things this object deliberately does NOT do (slice 071, R5/R6):
//
//   - It passes NO `name`. An API-provided name is a static tab title, which is what
//     kept the tab showing the tmux session name instead of the OSC title Claude Code
//     sets and tmux propagates (`set-titles on` + `set-titles-string "#T"`, set
//     globally by the worker). The panel's identity travels in `env` above, so
//     nothing needs the title to hold still.
//   - It launches the attach as the terminal's OWN process — shellPath + shellArgs
//     off the descriptor — rather than leaving the panel to start a shell that a
//     command is then typed into. No shell means nothing lands in ~/.bash_history,
//     and `kc session attach` needs nothing a shell would set up: it reads no
//     environment variables, is cwd-independent, and resolves off the PATH the pod
//     spec already sets.
export function buildTerminalOptions(
  panel: PanelDescriptor,
  iconPath: ThemeIcon
): TerminalOptions {
  return {
    cwd: panel.cwd,
    shellPath: panel.shellPath,
    shellArgs: panel.shellArgs,
    iconPath,
    isTransient: true,
    env: { [SESSION_NAME_ENV_VAR]: panel.name },
  };
}

// The read-back half of the identity above: the session name a live terminal is
// attached to, or '' when this extension did not create it.
//
// '' is the whole answer for a foreign terminal — the operator's own shell, another
// extension's terminal, or one created before this version activated. Those carry no
// injected env, and returning '' rather than undefined is what lets the callers treat
// "not one of ours" uniformly: a panel name is always non-empty (planRestore/planOpen
// only ever emit well-formed descriptors), so '' can never collide with a real
// session name and a foreign terminal can never be mistaken for a session panel.
//
// A terminal created before this version activated is equally a non-match, which is
// harmless: isTransient: true means no extension-created terminal survives a reload,
// so after one there are none of ours to recognise and restore runs fresh.
//
// `creationOptions` is the union of the two terminal kinds and only a shell terminal's
// half carries `env`, so the read narrows to it: a pty-backed terminal is never one of
// this extension's panels and answers '' like any other.
export function sessionNameOfTerminal(terminal: Terminal | undefined): string {
  const options = terminal && terminal.creationOptions;
  const env = options && 'env' in options ? options.env : undefined;
  const name = env && env[SESSION_NAME_ENV_VAR];
  return typeof name === 'string' ? name : '';
}
