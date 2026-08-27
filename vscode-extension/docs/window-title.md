# The window title — `${kubecoderRootName}` and `${kubecoderEnvironmentName}` (D175, D220)

Two VS Code windows connected to two env pods look identical in the title bar. This extension
contributes **two window-title variables**, either of which puts the environment in the title bar,
so they do not.

## What is contributed, and what is not

The extension registers **two** variables, `kubecoderRootName` and `kubecoderEnvironmentName`, and
they are **alternatives to each other** rather than parts of one title. It writes no VS Code
settings, seeds no settings file, and owns no title format string — the operator writes their own
`window.title` and puts whichever they want in it. Nothing generates a `*.code-workspace` file
either; doing so would flip the tunnel's deep link from the folder to the file.

`${kubecoderRootName}` is a **complete replacement for the built-in `${rootName}`**. `${rootName}`
renders the workspace label, then a `(Workspace)` indicator when one applies, then a bracketed
remote-name suffix. `${kubecoderRootName}` mirrors that composition exactly and substitutes
`KubeCoder: <env-id>` for the remote name.

`${kubecoderEnvironmentName}` is the **environment's name and nothing else** — no folder or
workspace label, no `(Workspace)` indicator, no bracketed suffix — for a template that wants to
place the environment somewhere of its own rather than swap out `${rootName}`.

## What `${kubecoderRootName}` renders

| Window opened as | Display name | `${kubecoderRootName}` |
|---|---|---|
| folder | unset | `IoTSupport [KubeCoder: pvginkel-iotsupport-123456]` |
| workspace | unset | `IoTSupport (Workspace) [KubeCoder: pvginkel-iotsupport-123456]` |
| folder | set | `IoTSupport-Env-1 [KubeCoder: pvginkel-iotsupport-123456]` |
| workspace | set | `IoTSupport-Env-1 [KubeCoder: pvginkel-iotsupport-123456]` |

So the label is the environment's display name when one is set, otherwise the workspace or folder
label; the `" (Workspace)"` indicator appears **only on that fallback path**; and
`` ` [KubeCoder: <env-id>]` `` is always appended.

Edge behaviour, all in `lib/title.ts`:

- **Empty window** (no folder, no workspace): the suffix stands alone, with no leading space.
- **Whitespace-only display name**: treated as unset, so the label falls back rather than vanishing.
- **Missing env-id**: the bracketed suffix is dropped rather than rendering `KubeCoder: undefined`.
  A usable title beats a broken one.
- **Untitled workspace**: renders `Untitled (Workspace)`, matching VS Code's own label service,
  rather than exposing the timestamp its path is made of.

## What `${kubecoderEnvironmentName}` renders

The display name where there is one, otherwise the env-id, otherwise the empty string:

| Display name | `${kubecoderEnvironmentName}` |
|---|---|
| set | `IoTSupport-Env-1` |
| unset (or whitespace-only) | `pvginkel-iotsupport-123456` |

It shares only one rule with its sibling — a whitespace-only display name is not a name — and takes
no other branch: the window's folder or workspace plays no part, so an unnamed environment renders
its id rather than the folder label. A name that *is* set renders verbatim, spaces and brackets
included, exactly as it does inside `${kubecoderRootName}`'s label.

The **empty** resolution needs no special case (operator ruling): `registerWindowTitleVariable` binds
a name to a context key, and an unset context key already resolves to the empty string rather than to
a fallback, so setting the key to `''` is what the API does on its own. Neither input can actually
reach it in a live pod — the controller stores no whitespace-only name, since a blank rename is a
clear ([controller operations.md](../../controller/docs/lifecycle/operations.md)) — and the pod spec
always sets `KUBECODER_ENVIRONMENT_ID`.

## The inputs behind both

- **The env-id** comes from `KUBECODER_ENVIRONMENT_ID`, which the pod spec sets on the dev container
  and the extension host inherits. It is **opaque** — never parsed — and is read once, since it
  cannot change without a new pod, and a new pod is a new extension host. It is deliberately *not*
  taken from the tunnel name, which is a different, shorter string.
- **The display name** comes from the controller's **pushed environment record** — the same
  `GET /environments/{envId}/state` stream the [warning surface](environment-warnings.md) is built
  on — so a `kc env rename` arrives as a frame of its own. `/run/kubecoder/env-name` is read once,
  synchronously at activation, to **seed** the first paint before any frame has landed; it is never
  re-read, and the record wins outright from the first frame on.
  `KUBECODER_ENVIRONMENT_NAME` is usable as neither: it is the bring-up value and goes stale the
  moment `kc env rename` runs, because a running pod's environment cannot be mutated. An absent seed
  file and a `name` that is `null` on the wire both mean **unset**, and compose identically.

Both variables are composed from one name, so the two can never disagree about it. The window's
shape — folder name, workspace file — is captured once at activation, since the folder or workspace
a window was opened on is its identity, and only `${kubecoderRootName}` uses it. Only the display
name moves.

A window that subscribes to nothing keeps its seed. A pod missing any of the three controller
variables builds no stream at all ([environment-warnings.md](environment-warnings.md)); its title
renders the name read at activation and stops tracking renames from there, the same degradation the
warning surface takes on that pod.

## Why a context key

`registerWindowTitleVariable` binds a variable **name** to a **context key**; it does not take a
value. Each variable has a key of its own — `kubecoder.rootName` and `kubecoder.environmentName` —
and the extension sets both keys, then registers both variables. Two consequences shape the design:

- An **unset context key resolves to the empty string**, not to a fallback — so both keys are set
  *before* either variable is registered, or a title would show an empty segment until the first
  value landed.
- The title is **reactive**: the workbench re-renders when a context key the title depends on
  changes. Re-setting the keys is therefore the whole of live-rename tracking — no window reload,
  whichever of the two a template uses.

Registration is **idempotent but permanent**. The workbench dedupes by context key and offers no
unregister, so a re-activation is safe and there is deliberately no teardown pretending otherwise.

The title is recomposed on every pushed frame, but only a frame that **moves** the composed value
sets the keys again. The window's shape is fixed for its whole life, so the title changes if and
only if the name does — which is why memoizing on the composed `${kubecoderRootName}` alone is
enough to hold both keys still. That matters because a frame arrives on every change the controller
detects, and almost none of them is a rename. It also makes the logged `window title ${…} =` line
mean the title actually moved.

The seed is captured before the state subscription starts, so the fixed inputs and a name are
already in hand when the first frame lands — a frame arriving mid-activation renders a title rather
than meeting a half-built one.

## Why not `vscode.workspace.name`

The obvious shortcut is wrong. `vscode.workspace.name` is
`labelService.getWorkspaceLabel(workspace)` called with **no options**, i.e. default verbosity — so
it already carries both the `" (Workspace)"` indicator and the remote `[suffix]` that
`${kubecoderRootName}` exists to *replace*. Building on it would double the indicator and strand the
remote suffix in the title. `lib/title.ts` rebuilds the short, suffix-free label instead, using the
same basename rules VS Code's own short-verbosity branch uses: for a workspace, the basename minus the
`.code-workspace` extension; for a folder, the folder's basename, which is what
`WorkspaceFolder.name` already defaults to.

## The unguarded calls, and the engine floor

`registerWindowTitleVariable` is **not an API**. It is not stable, not proposed, and appears in no
`.d.ts` — it is an undocumented workbench command in `CommandsRegistry`, added by microsoft/vscode
PR #225408 and first shipped in **VS Code 1.93.0**. It is reachable from a remote/tunnel extension
host with no opt-in, but it carries **no stability contract**. Two things follow:

- **It is what puts a lower limit on `engines.vscode` at all** — 1.93.0 is the earliest server that
  carries the command. The declared floor sits well above it, for reasons that have nothing to do
  with this command ([packaging.md](packaging.md)).
- **The calls are deliberately unguarded** (operator ruling). If a future VS Code drops or renames
  the command, activation fails loudly rather than silently degrading to a default title. This is
  the one deliberate exception to the extension's never-throw-on-activation posture, which is why
  they run **last** in `activate` and their promise is what `activate` returns. Do not add a
  `try`/fallback around either.

Custom variables share the built-in namespace and are spread **first**, so a built-in silently wins
a name collision. Neither `kubecoderRootName` nor `kubecoderEnvironmentName` collides with one;
never register a variable named `rootName`.

Whether the workbench accepts the command, resolves either variable, and repaints on a rename is
[host behaviour checked live](live-verification.md).
