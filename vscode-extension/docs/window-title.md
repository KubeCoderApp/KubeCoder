# The window title — `${kubecoderRootName}` (D175)

Two VS Code windows connected to two env pods look identical in the title bar. This extension
contributes **one window-title variable** carrying the environment's identity, so they do not.

## What is contributed, and what is not

The extension registers **exactly one** variable, `kubecoderRootName`. It writes no VS Code
settings, seeds no settings file, and owns no title format string — the operator writes their
own `window.title` and puts `${kubecoderRootName}` in it. Nothing generates a
`*.code-workspace` file either; doing so would flip the tunnel's deep link from the folder to
the file.

The variable is a **complete replacement for the built-in `${rootName}`**, not an addition
beside it. `${rootName}` renders the workspace label, then a `(Workspace)` indicator when one
applies, then a bracketed remote-name suffix. `${kubecoderRootName}` mirrors that composition
exactly and substitutes `KubeCoder: <env-id>` for the remote name.

## What it renders

| Window opened as | Display name | `${kubecoderRootName}` |
|---|---|---|
| folder | unset | `IoTSupport [KubeCoder: pvginkel-iotsupport-123456]` |
| workspace | unset | `IoTSupport (Workspace) [KubeCoder: pvginkel-iotsupport-123456]` |
| folder | set | `IoTSupport-Env-1 [KubeCoder: pvginkel-iotsupport-123456]` |
| workspace | set | `IoTSupport-Env-1 [KubeCoder: pvginkel-iotsupport-123456]` |

So the label is the environment's display name when one is set, otherwise the workspace or
folder label; the `" (Workspace)"` indicator appears **only on that fallback path**; and
`` ` [KubeCoder: <env-id>]` `` is always appended.

Edge behaviour, all in `lib/title.js` and unit-covered:

- **Empty window** (no folder, no workspace): the suffix stands alone — no leading space.
- **Whitespace-only display name**: treated as unset, so the label falls back rather than
  vanishing.
- **Missing env-id**: the bracketed suffix is dropped rather than rendering
  `KubeCoder: undefined`. A usable title beats a broken one.
- **Untitled workspace**: renders `Untitled (Workspace)`, matching VS Code's own label service,
  rather than exposing the timestamp its path is made of.

## The two inputs

- **The env-id** comes from `KUBECODER_ENVIRONMENT_ID`, which the pod spec sets on the dev
  container and the extension host inherits. It is **opaque** — never parsed — and is read once,
  since it cannot change without a new pod. It is deliberately *not* taken from the tunnel name,
  which is a different, shorter string.
- **The display name** comes from `/run/kubecoder/env-name`, which is the only *live* source.
  `KUBECODER_ENVIRONMENT_NAME` is the bring-up value and goes stale the moment `kc env rename`
  runs, because a running pod's environment cannot be mutated. An **absent file means unset**.

## Why a context key, and why a directory watch

`registerWindowTitleVariable` binds a variable **name** to a **context key**; it does not take a
value. The extension sets the key, then registers the variable against it. Two consequences
shape the design:

- An **unset context key resolves to the empty string**, not to a fallback — so the key is set
  *before* the variable is registered, or the title would show an empty segment until the first
  value landed.
- The title is **reactive**: the workbench re-renders when a context key the title depends on
  changes. Re-setting the key is therefore the whole of live-rename tracking — no window reload.

Registration is **idempotent but permanent**; the workbench dedupes by context key and offers no
unregister, so a re-activation is safe and there is no teardown pretending otherwise.

There is **no push channel** for a rename — the worker's localhost SSE carries session events
only — so the change signal is an `fs` watch. It watches the **directory** `/run/kubecoder`, not
the file: the worker writes the name tmp-then-rename, so a watch registered on the file's inode
goes stale after the first rename. That same rename is why `env-name.tmp` generates events of
its own, which are filtered by filename. The watch is registered as a `context.subscriptions`
disposable so a window reload does not leak it.

## Why not `vscode.workspace.name`

The obvious shortcut is wrong. `vscode.workspace.name` is
`labelService.getWorkspaceLabel(workspace)` called with **no options**, i.e. default verbosity —
so it already carries both the `" (Workspace)"` indicator and the remote `[suffix]` that this
variable exists to *replace*. Building on it would double the indicator and strand the remote
suffix in the title. `lib/title.js` rebuilds the short, suffix-free label instead, using the same
basename rules VS Code's own short-verbosity branch uses: for a workspace, the basename minus the
`.code-workspace` extension; for a folder, the folder's basename, which is what
`WorkspaceFolder.name` already defaults to.

## The unguarded call, and the engine floor

`registerWindowTitleVariable` is **not an API**. It is not stable, not proposed, and appears in
no `.d.ts` — it is an undocumented workbench command in `CommandsRegistry`, added by
microsoft/vscode PR #225408 and first shipped in **VS Code 1.93.0**. It is reachable from a
remote/tunnel extension host with no opt-in, but it carries **no stability contract**.

Two things follow:

- **`engines.vscode` is `^1.93.0`** because of it, and `@types/vscode` is pinned to that floor
  (see [packaging.md](packaging.md)).
- **The call is deliberately unguarded** (operator ruling). If a future VS Code drops or renames
  the command, activation fails loudly rather than silently degrading to a default title. This is
  the one deliberate exception to the extension's never-throw-on-activation posture, which is why
  it runs **last** in `activate` and its promise is what `activate` returns — everything else is
  already wired by the time it can fail. Do not add a `try`/fallback around it.

Custom variables share the built-in namespace and are spread **first**, so a built-in silently
wins a name collision. `kubecoderRootName` collides with nothing; never register a variable named
`rootName`.

## What is not automated

That the workbench accepts the command at all, that `${kubecoderRootName}` resolves inside a real
`window.title`, and that a live `kc env rename` re-renders the title without a reload are all
host-bound and **live-verification only** — see [testing.md](testing.md).
