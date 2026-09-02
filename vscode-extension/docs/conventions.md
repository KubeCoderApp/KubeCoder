# What the extension is (D095)

KubeCoder knows things the VS Code window connected to an env pod does not: which sessions are
alive, what the environment is called, what the controller has recorded against it. That state
exists already; what is missing is any path by which the connected window learns it. This extension
is that path.

The remit runs **both ways**, and it is the way back that needs the boundary. The extension carries
KubeCoder's state into the window, and it may act back on **its own** environment — but only as an
action the operator initiated, in that window, by pressing something on a surface this extension
drew. **No timer, watch, event handler or activation path may take an action of its own.**

What that bars is *action*, not activity. The extension may also **report**, in the background and
unprompted, a fact only this window knows — where the report is a statement rather than an
instruction, carries no operator-visible action of its own, and leaves what to make of it entirely to
the component receiving it. [Reporting this window's session viewers](viewer-presence.md) is the
worked case: a heartbeat and two terminal events tell the worker which tmux clients this window is
showing, and nothing else. The worker's reaper acts on that — including in ways the operator sees,
since detaching a client closes its panel — but the rule it acts by is the worker's, stated where it
lives, and no press in this window ever chose it.

The rule names no particular action, and no particular mechanism: the restart behind the warning
surface and the palette's own Stop and Restart entries go through KubeCoder's own APIs, the
`kc project` commands run `kc` where the operator can read it — a panel or a task terminal — and the
absent-manifest offer writes a file into the operator's own tree — each is an example of an
operator-initiated action, none is the extent of what is allowed.

## What the credential reaches (D102)

D095 says what the extension is *permitted* to do; **D102** says what its credential can *reach*,
and that is a separate question with a separate answer. Every northward call carries this pod's
per-env self-action token, and the controller's guard admits that principal only on a whitelisted
self-action whose route `{env_id}` is the token's own env — so a route with no `{env_id}`, an
operator-only route such as `GET /environments`, and every other environment are all out of reach.
That set is the guard's to state and to widen:
[controller/docs/architecture/auth.md](../../controller/docs/architecture/auth.md). Do not express
it by narrowing the remit above.

## The four things under that remit

- **Session panels.** The worker revives the tmux sessions themselves on a pod restart, but that
  revival is pod-side — VS Code's reconnecting window has no idea those sessions exist, so the
  panels are gone. The extension reads the live session list and reopens one freshly-attached panel
  per session. Restoring never starts, stops, or recreates a session:
  [restore-flow.md](restore-flow.md).
- **The window title.** It contributes two window-title variables — one carrying the environment's
  identity, one its name alone — so two env windows are tellable apart at a glance. It contributes
  the variables and nothing more: the `window.title` template stays the operator's:
  [window-title.md](window-title.md).
- **Environment warnings.** The controller records an environment's issues on the environment
  itself, and a window attached to an unhappy pod showed none of them. The extension holds one
  stream carrying the environment's whole state — on connect and again on every change — and stands
  up a status-bar item and a notification off it; both carry the **Restart** button that applies this
  environment's on-disk configuration by recreating its pod — the extension acting back, on the
  operator's press: [environment-warnings.md](environment-warnings.md).
- **Palette commands.** The environment's own verbs are things a window attached to the pod could
  otherwise reach only by opening a terminal and typing them. The extension puts them on F1 instead —
  and the session command on a title action in the terminal panel's toolbar as well: starting a
  Claude session and each `kc project` verb in the env's primary repo, each running on an explicit
  invocation in a terminal the operator can read — the session command's own panel, or the
  task terminal a `kc project` verb runs in and leaves standing — plus the two lifecycle entries,
  Stop and Restart, which run no `kc` at all and reach the controller behind a modal instead. The one
  that writes (a starter `.kubecoder/project.yaml`) writes only on a second, explicit press:
  [palette-commands.md](palette-commands.md).

The sources feeding those features: the worker's unauthenticated localhost surface
(`GET http://127.0.0.1:44556/local/sessions` and its `…/sessions/events` SSE channel, D071), the
per-pod env-name file `/run/kubecoder/env-name` read once to seed the window title, and the
controller's REST surface ① for this environment alone, called as an in-pod principal (D101) — two
request-less POSTs and the pushed-state stream.

## Why this is not a D073 violation

D073 bars the **worker** from delivering VS Code config or task files into operator `/work/<repo>`
trees. This extension is a companion to that rule rather than a breach of it: it is installed
**programmatically** into KubeCoder-owned VS Code server infrastructure, honours no VS Code config
file, and writes no VS Code configuration anywhere. Its palette entries are the sharpest case — they
are exactly what a per-repo `tasks.json` would have been, delivered as contributed commands with
nothing on disk behind them. The six `kc project` entries go further and run their verb as a real
`vscode.Task`, which is worth stating plainly rather than leaving to be discovered: the task is built
in memory when the entry is invoked and executed directly, so nothing is contributed to a task list
and no file lands in a tree for an operator to commit by accident. A future reader should not delete
any of it as a D073 violation.

The starter `.kubecoder/project.yaml` the absent-manifest offer writes does land in an operator tree,
and it is still not that rule: it is neither VS Code configuration nor delivered — the operator asked
for that file by pressing the button that names it.

The window title holds the same line rather than crossing it. The value is **contributed** through a
workbench command, so the extension writes no settings file anywhere and the operator's own
`window.title` stays the only place a template lives.

## Workspace extension kind

`package.json` declares `extensionKind: ["workspace"]` and
`capabilities.untrustedWorkspaces.supported: true`.

The workspace kind is load-bearing: the extension must run **pod/remote-side** to reach
`127.0.0.1:44556` inside the env pod, not on the operator's local UI host. Declaring
untrusted-workspace support is what lets it activate with no workspace-trust seeding.

It is also what makes the desktop extension a separate package rather than a mode of this one: that
one declares `extensionKind: ["ui"]` and must run on the operator's machine, where none of the
surfaces above exist ([vscode-desktop/docs/conventions.md](../../vscode-desktop/docs/conventions.md)).
The two can share a window, and each contributes its own command-id namespace so the window's single
command registry holds both.

Activation is `onStartupFinished`, and the contributed commands are inventoried in
[palette-commands.md](palette-commands.md) — all but one of them a `KubeCoder:` palette entry.
