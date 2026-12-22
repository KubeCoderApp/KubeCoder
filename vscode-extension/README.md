# KubeCoder Session Restore

A small VS Code **workspace** extension that makes a KubeCoder environment's state visible in the VS
Code window connected to its pod.

## What it does

**Session panels.** When VS Code starts inside an env pod, the extension reads the live session list
from the worker's localhost surface `GET http://127.0.0.1:44556/local/sessions`, keeps the running
interactive ones, and scopes them to the open workspace folders — a session opens when its recorded
`cwd` is equal to, or nested under, an opened folder (longest match wins). With no folders open,
every running session opens. Each panel is a `kc session attach <name>` process, launched directly
in the session's `cwd` with the sparkle icon; every panel is revealed and only the first, in
numeric-aware name order, takes focus.

Sessions created *after* startup — from Telegram or the in-pod CLI — open as they appear, via a
long-lived SSE consumer on the same localhost surface. When several windows are attached to one pod,
a session started from one of them opens its panel in that window alone.

It is idempotent: a session that already has a panel is skipped, so re-running the restore does not
double-open. The command **"KubeCoder: Restore Session Terminals"** (`kubecoder.restoreSessions`)
re-runs it on demand.

It does **not** create, stop, or recreate sessions — the worker already revives them on a pod
restart. This extension only reopens panels and re-attaches. Every read-failure mode (connection
refused, timeout, non-200, invalid JSON, a body that is not an object, a non-array session list)
resolves to "open nothing, never throw on activation", and malformed entries are skipped one by one.
An **absent** session list is not one of them: the worker drops the key when the list is empty, so
that body is simply a pod with no sessions.

**Viewer presence.** While the window is connected it POSTs the tmux client pids of its open session
panels to `POST http://127.0.0.1:44556/local/viewers`, every five seconds and on panel open/close.
A tunnel that drops leaves the `tmux attach` behind it running, so the worker cannot tell a live
panel from an orphan by looking — this heartbeat is how it can, and the silence when the window goes
away is what lets it detach the phantom. The extension host outlives its window, so each report
asks the window a round trip first, and the reports go out only while the window has answered within
the last 3 minutes. The same heartbeat is how the environment knows a
window is connected at all, which counts as the environment being in use.
A failed report names its cause once and the heartbeat
carries on; a worker that does not know the route costs nothing. The worker's half:
[`../worker/docs/sessions/phantom-attach-reaper.md`](../worker/docs/sessions/phantom-attach-reaper.md).

**Window title.** It contributes two window-title variables — `${kubecoderRootName}`, the
environment's identity in the shape the built-in `${rootName}` has, and
`${kubecoderEnvironmentName}`, the environment's name alone — so two env windows are tellable apart.
They are alternatives to each other. The operator writes the `window.title` template; the extension
writes no VS Code settings.

**Environment warnings.** When the controller has recorded issues against the environment — the
refusal that put it on the recovery floor, say — the window would otherwise show none of them. The
extension holds one connection to the controller carrying this environment's whole state, on connect
and again on every change, so an entry that lands while the window is attached reaches it without a
reattach. When the list is non-empty it stands up a status-bar item whose tooltip lists the issues
and a notification carrying the first of them; while the environment's start-up setup is still
running and it reports nothing, the item carries a spinner instead and is no way in to anything. An
item standing on issues, and the notification beside it, both offer **Restart**, which opens one
confirmation dialog and then applies the environment's on-disk configuration by recreating its pod. The call runs in-process against the controller's REST surface, scoped to this
environment by the pod's own token. The controller validates the configuration **before** it stops
anything, so a faulty one is reported with its error while the environment keeps running.

**Palette commands.** The environment's own verbs are `kc` subcommands a window attached to the pod
could otherwise reach only by opening a terminal and typing them; the extension puts them on F1
instead. **"KubeCoder: Start Claude Session"** starts a Claude session and opens its panel — a
sparkle button in the terminal panel's title bar runs the same command — and six entries run the
`kc project` verbs in the environment's primary repo as a `vscode.Task` in a terminal the operator
can read: **"KubeCoder: Setup Project"**, **"KubeCoder: Build Project"**,
**"KubeCoder: Test Project"**, **"KubeCoder: Lint Project"**,
**"KubeCoder: List Project Components"** and **"KubeCoder: Project Info"**. Every one runs on an
explicit invocation, and the only one that writes — a starter `.kubecoder/project.yaml` when the
manifest is absent — writes on a second, explicit press.

**KubeCoder: Stop Environment** and **KubeCoder: Restart Environment** join the palette with a modal
confirmation each — the two commands that take down the pod this window is attached to. Stop leaves
the environment stopped until it is started again; Restart re-reads its configuration and recreates
the pod, and an invalid configuration is refused with its error while the environment keeps
running.

## Build

```bash
npm ci            # install the four devDependencies from the committed lockfile
npm test          # compile, then run the suite (node --test over out/test/)
npm run typecheck # tsc --noEmit over the generated wire contracts in contracts/
npm run package   # produce kubecoder-session-restore-<version>.vsix (vsce package)
```

TypeScript against the host-provided `vscode` module, compiled by `tsc` under `strict` into `out/`
— no bundler, and **zero runtime dependencies**. The suite runs that compiled tree, so what it
exercises is what the `.vsix` carries. A second, separate `tsc` run compiles
`contracts/contracts.d.ts`, the committed TypeScript projection of the wire contracts, and is the
local half of the repo's contracts drift gate. Neither the compiled tree nor the built `.vsix` is
committed; nothing under `contracts/` is packaged into the artifact.

## How it reaches a pod

CI packages this directory into a `.vsix` that ships as its **own** `scratch` image, carrying that
one file at its root. The controller mounts it into the env pod as a read-only ImageVolume at
`/opt/kubecoder/share`, on the dev container alone; the worker's binaries arrive on a separate
ImageVolume at the sibling `/opt/kubecoder/bin`. The worker installs it into the VS Code servers a
window on the pod runs on — `--install-extension` on a `code tunnel` start, and, for Remote-SSH and
the web editor, one install per pod through the first server tree that appears — so a reconnecting
VS Code window already has it. Hop by hop:
[`docs/packaging.md`](docs/packaging.md).

## Documentation

Design and conventions live in [`docs/`](docs/index.md). The worker's half of the install chain is
in [`../worker/docs/vscode-extension.md`](../worker/docs/vscode-extension.md).

## License

MIT.
