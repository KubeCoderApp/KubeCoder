# What the extension is (D095)

The env pod knows things the VS Code window connected to it does not: which sessions are alive,
what the environment is called. That state exists pod-side already; what is missing is any path by
which the reconnecting window learns it. This extension is that path, and only that path. It
carries state **into** the UI and never changes the state itself.

## The two things under that remit

- **Session panels.** The worker revives the tmux sessions themselves on a pod restart, but that
  revival is pod-side — VS Code's reconnecting window has no idea those sessions exist, so the
  panels are gone. The extension reads the live session list and reopens one freshly-attached panel
  per session. It never starts, stops, or recreates a session:
  [restore-flow.md](restore-flow.md).
- **The window title.** It contributes a single window-title variable carrying the environment's
  identity, so two env windows are tellable apart at a glance. It contributes the variable and
  nothing more — the `window.title` template stays the operator's:
  [window-title.md](window-title.md).

Both halves are **reads**, of two pod-local sources: the worker's unauthenticated localhost surface
(`GET http://127.0.0.1:44556/local/sessions` and its `…/events` SSE channel, D071) and the per-pod
env-name file `/run/kubecoder/env-name`. Neither touches a wire contract.

## Why this is not a D073 violation

D073 bars the worker from delivering VS Code config or task files into operator `/work/<repo>`
trees. This extension is a companion to that rule rather than a breach of it: it is installed
**programmatically** into KubeCoder-owned VS Code server infrastructure, honours no VS Code config
file, and touches no operator tree. A future reader should not delete it as a D073 violation.

The window title holds the same line rather than crossing it. The value is **contributed** through a
workbench command, so the extension writes no settings file anywhere and the operator's own
`window.title` stays the only place a template lives.

## Workspace extension kind

`package.json` declares `extensionKind: ["workspace"]` and
`capabilities.untrustedWorkspaces.supported: true`.

The workspace kind is load-bearing: the extension must run **pod/remote-side** to reach
`127.0.0.1:44556` inside the env pod, not on the operator's local UI host. Declaring
untrusted-workspace support is what lets it activate with no workspace-trust seeding.

Activation is `onStartupFinished`, and the single contributed command is
`kubecoder.restoreSessions` ("KubeCoder: Restore Session Terminals"), which re-runs the restore on
demand.
