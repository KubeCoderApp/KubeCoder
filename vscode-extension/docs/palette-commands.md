# The contributed command surface

Everything the extension puts on F1, and the one button beside it. Ten palette entries, each
declared in `package.json` under `contributes.commands` and registered in `activate`,
unconditionally:

| Palette entry | Command id | What it does |
| --- | --- | --- |
| KubeCoder: Restore Session Terminals | `kubecoder.restoreSessions` | re-runs the boot restore ([restore-flow.md](restore-flow.md)) |
| KubeCoder: Start Claude Session | `kubecoder.startSession` | a panel running `kc session --ui --attach --omit-current-folder` in the work root |
| KubeCoder: Stop Environment | `kubecoder.stopEnvironment` | a modal confirmation, then `POST /environments/{envId}/stop` — the environment stays down until it is started again |
| KubeCoder: Restart Environment | `kubecoder.restartEnvironment` | a modal confirmation, then `POST /environments/{envId}/restart` — the configuration is re-read and the pod recreated |
| KubeCoder: Setup Project | `kubecoder.projectSetup` | `kc project setup` in the env's primary repo |
| KubeCoder: Build Project | `kubecoder.projectBuild` | `kc project build`, likewise |
| KubeCoder: Test Project | `kubecoder.projectTest` | `kc project test`, likewise |
| KubeCoder: Lint Project | `kubecoder.projectLint` | `kc project lint`, likewise |
| KubeCoder: List Project Components | `kubecoder.projectList` | `kc project list`, likewise |
| KubeCoder: Project Info | `kubecoder.projectInfo` | `kc project info`, likewise |

An eleventh command is contributed and registered the same way but is **not on F1**:
`kubecoder.openSessionPanel` carries a `commandPalette` entry of `when: false`, because it acts on
the session its caller names and F1 supplies no argument. Its caller is the desktop extension, from
the other extension host in the same window
([panel-lifecycle.md](panel-lifecycle.md#the-third-caller--the-desktop-extensions-attach)).

All ten are **contributed commands**: the extension registers no `TaskProvider` and contributes no
`taskDefinitions`, so none of this is reachable through "Tasks: Run Task" — and nothing is written
into a repository's `.vscode/` to make it reachable (D073,
[worker/docs/binary-modes.md](../../worker/docs/binary-modes.md#no-vs-code-tasks)). The six `kc
project` entries do run their verb as a `vscode.Task`, but that task is built in code at invocation
and handed straight to `vscode.tasks.executeTask`: it is executed, never *provided*, so it lives for
the length of one run and appears in no task list. Each id is stated twice, in `package.json` and in
`lib/commands.ts`, and a mismatch would resolve the palette entry to nothing rather than failing
loudly, so the test suite asserts the shipped manifest against the registered constants — and
asserts the absence of the contributed task surface with it.

Every handler is registered at activation and does its own work at **invocation**. Nothing is cached
and no precondition is evaluated at startup, which is why there is no `commandPalette` `when`-clause,
no context key and no `FileSystemWatcher`: a repository that becomes runnable after the window opened
needs no detection. The handlers are also deliberately **unguarded** — the project ones return their
promise uncaught — because they run long after activation, so a failure is the command's own error to
report rather than something the never-throw activation posture should swallow.

## The button in the terminal panel

`kubecoder.startSession` is contributed a second time, as a **title action**: one `view/title` entry
under `contributes.menus`, gated `when: view == terminal`, in group `navigation@0`. It names the same
registered id the palette entry does and carries no handler of its own, so the button and F1 are two
ways into one command and nothing behind it branches on which was pressed. The gate is the
workbench's own view key — the extension neither sets it nor watches anything to keep it true — and
the button is absent outside an environment structurally rather than by that gate: an extension of
the workspace kind exists only in a window attached to a pod
([conventions.md](conventions.md#workspace-extension-kind)).

One member on the command entry carries the button's presentation, and no other contributed command
here has it: `"icon": "$(sparkle)"`, the glyph the command's own panel already gets. VS Code shows
the icon when a menu item is drawn as a button, and the button's hover is the command's label — the
full `KubeCoder: Start Claude Session` that F1 shows, because the prefix lives in each `title` here
rather than in a `category`, and nothing strips it for a toolbar. There is deliberately no
`shortTitle`: the terminal panel's toolbar does not render one, so it would name a label that never
appears. The order number ranks the entry inside `navigation`, and `@0` asks for the lead — ahead of
the workbench's own new-terminal `+`.

Nothing past the manifest is assertable without a host: the suite compares the `view/title` array
whole against the registered id and pins the icon and the absent short title, while whether the
workbench renders the entry at all and where `@0` lands it are the operator's checks
([live-verification.md](live-verification.md#the-terminal-panel-toolbar-button)).

## The two lifecycle entries ask first

**Stop Environment** and **Restart** run no `kc` and take neither model below: each is a controller
call over `lib/controller.ts` — `POST /environments/{envId}/stop`, `POST
/environments/{envId}/restart` — with a **modal confirmation** in front of it. Stop's confirmation is
the one #553 asked for and it lives here rather than in `kc env stop`, which fires immediately like
every other `kc env` verb: a dialog belongs where there is a window to show it in, and Restart is
shaped the same way for the same reason.

These two alone are gated because of what they cost: the pod this window is attached to, and with it
every session running in it. Each dialog names the environment — its display name as the last
pushed environment record carried it, the activation seed until a frame has landed, and the env id
as the fallback when no name is set ([window-title.md](window-title.md)) — and
says what its own verb costs. Stop: the window loses its connection, the sessions end, and the
environment stays stopped until it is started again. Restart: the environment's configuration is
re-read and its pod recreated, so the window loses its connection and the sessions end — and an
invalid configuration is refused with its error while the environment keeps running, which is the
normal non-`ok` case here rather than an edge, since a restart validates before it mutates. Only the
`Stop` and `Restart` buttons act; Cancel, Escape and a dismissal fire nothing.

**Nothing handles the window losing its own pod**, on either entry — no teardown, no reconnect, no
status-bar state. After a restart the new pod's extension host activates on `onStartupFinished` and
the session panels come back through the boot restore ([restore-flow.md](restore-flow.md)); the
dialog copy is the whole of what the operator is told about it beforehand.

The copy, the button and the id live in `lib/commands.ts` so the whole decision is assertable with no
host; `extension.ts` owns the `showWarningMessage` call and the POST. The precondition —
`readControllerConfig(process.env)` — is read at **invocation**, like the `kc project` verbs', so
neither entry depends on the warning surface having been built, or on the environment reporting
anything at all.

**The palette's Restart is not the warning surface's restart.** That flow refuses unless a standing
issue list exists ([environment-warnings.md](environment-warnings.md)), and a healthy environment is
exactly when this entry is reached for — so this is a separate command with its own dialog, and it
sets none of that surface's state: no in-flight guard, no `restarting` item. The warning surface's
own **Restart** button remains deliberately absent from the palette.

## Two execution models, on purpose

The `kc`-running entries do not all reach `kc` the same way, and the split is an **operator ruling**
rather than an inconsistency to tidy up:

| | Start Claude Session | the six `kc project` verbs |
| --- | --- | --- |
| host call | `createTerminal` (`runLaunchedCommand`) | `tasks.executeTask` (`runProjectTask`) |
| built by | `startSessionCommand` + `buildLaunchedCommandOptions` | `projectTask` + `buildProjectTaskPresentation` |
| descriptor carries | `shellPath` + `shellArgs` | `label`, `type`, `source`, `command`, `cwd` |
| what runs `kc` | the panel's own process | the task's shell |
| when the command exits | the panel **closes** | the task terminal **stays**, output readable |

**Start Claude Session takes the terminal.** Its command is the panel's own process, the same model
`openPanel` uses for a session panel ([panel-lifecycle.md](panel-lifecycle.md)) — no shell, so the
argv reaches `kc` unsplit and unquoted, nothing lands in `~/.bash_history`, and leaving the session
closes the tab instead of dropping the operator at a prompt in a panel they never asked for.

**The `kc project` verbs run as a task**, because a build's output has to stay readable after the
build ends — cancel out of a run or watch one fail, and a launched process would take the panel and
the output with it. A task terminal outlives its command, and that alone is why these verbs are
tasks. Scanning that output is no part of it — the operator reads it — so the task is constructed
with an **empty problem-matcher list**.

It is the operator's `tasks.json` definition built in code, since nothing may be written into a
repository's `.vscode/`. Every field maps onto the API except `icon`, which `vscode.Task` does not
carry at all in the pinned API — it was dropped rather than approximated, so this is the one command
path with no sparkle icon on it. The scope is `TaskScope.Workspace` and the definition is
`{type: 'shell'}`, the built-in type rather than a contributed one. Two constructor values have no
`tasks.json` counterpart: `source`, which is `KubeCoder`, and the **label, which is the command line
itself** (`kc project build`) — `panel: dedicated` keys terminal reuse on the label, so a shared one
would land a `test` run in the `build` verb's terminal and the six have to differ. The rest is the
ruled presentation: dedicated panel, always revealed, focused, and `showReuseMessage: false` so the
"Terminal will be reused" banner stays off the output the operator is reading.

The Start Claude Session panel takes focus for the reason the task is focused — the operator just
invoked the command — and `isTransient: true`, the absent `name` and the sparkle icon hold for it
exactly as they do for session panels. The `kc project` verbs create no terminal of their
own, so none of those apply to them.

### The Start Claude Session panel's identity

That panel is opened *before* its session exists: the picker inside it decides which session it lands
on, so there is no name to inject at create time. It carries a **launch id** instead, and the
session's name arrives afterwards on the open-session signal its own `kc` emits —
[launch-id-channel.md](launch-id-channel.md). That is what makes a session started here visible to
the double-open guard, so running **KubeCoder: Restore Session Terminals** afterwards opens no second
panel onto it and attaches no second tmux client.

## Starting a session

The line is `kc session --ui --attach --omit-current-folder`, and the working directory is the
terminal's — the **work root**, from `KUBECODER_WORK_ROOT` with `/work` as the default, the same
resolution the worker applies. The command line carries no `--cwd`, on the operator's ruling: `--cwd`
would aim the picker's New tab at the work root and put back the very row `--omit-current-folder`
drops, since the work root is not a repository anyone starts a session in.

`--attach` makes the panel the session: `kc` attaches in place rather than asking a window to open a
second panel for it. It still emits the open-session signal, because this panel's environment carries
a launch id and that emit is the only way the extension learns which session the picker landed on
([launch-id-channel.md](launch-id-channel.md)).

## The `kc project` verbs

**Where they run.** The env's **primary repo** — `repoDirs[0]` from the environment manifest, joined
onto the work root. The manifest is read at every invocation from `KUBECODER_ENV_JSON` (default
`/etc/kubecoder/env.json`), and `repoDirs` entries are bare directory *names*, so the join is not
optional: unjoined, the commands would resolve against whatever directory the extension host happens
to sit in. That the first entry is the primary repo holds by construction — the controller composes
`repo_dirs` as the primary entry plus the manifest's extras. It is **not** `workspaceFolders[0]`.

That directory reaches the host as the task execution's `cwd`, and the command line carries the bare
verb and nothing else: no `--project`, no `-v`. `kc project` resolves its manifest against the process
working directory with no upward tree-walk
([worker/docs/project.md](../../worker/docs/project.md)), so the cwd *is* the component selection, and
the palette has no way to ask for a narrower one.

**When there is no primary repo to run in** — an unreadable or malformed `env.json`, a `repoDirs` that
is absent or empty (both legal), or a first entry that is not a readable directory on disk — the
command reports that in one notification and runs nothing. The on-disk question is asked as a stat,
not an existence check, and it has **three** answers, told apart in the report: the path *does not
exist*, it exists and *is not a directory* (a regular file at `/work/<Repo>` is not a repository, and
an existence check would have passed it), or it *could not be read*, named with the cause. That third
one is why the stat sits in a `try`: `throwIfNoEntry: false` suppresses only the not-there errors, so
a symlink loop (ELOOP) or an unsearchable parent (EACCES) still throws, and a throw escaping here
would reach the operator as VS Code's generic command-failed toast instead of the report this guard
exists to produce. It invents no fallback directory: with no primary repo there is
no directory these commands could honestly run in.

That check is load-bearing rather than defensive. A `/work/<Repo>` created by anything but the
controller's clone is a state no later restart heals — the clone is guarded on `dest/.git`
being a directory, so a non-empty tree without one takes the clone branch, `git clone` refuses it,
and the controller never deletes a checkout (D045/D090). Nothing on this path may create that
directory, which is why the create-offer below asks the same question again at the moment it writes.

**The guard set mirrors the verbs' own exit codes**, and is not a policy choice made here: `setup`,
`build`, `test`, `lint` and `list` exit 1 on an absent `.kubecoder/project.yaml`, so those five check
for it first; `info` reports that state itself and exits 0, so it runs ungated and says its own piece.
The manifest check is a plain existence stat — no YAML parsing.

### The absent-manifest offer

A repository with no `.kubecoder/project.yaml` is the **common** case, not an edge case, so the five
guarded verbs report it with a button rather than a bare failure: the notification names the file and
the verb that wanted it, and offers to create one. Only that button writes — every other resolution,
a dismissal included, yields nothing and touches no tree.

Accepting writes a starter manifest and opens it in the editor. The file is **entirely comments**,
which `kc project` reads as a valid manifest with no components, so it configures nothing and claims
nothing: it is a place to start, and it says so in its own text. It is written with `wx`, so a
manifest that appeared between the check and the press is *opened, not overwritten*.

Both of the offer's inputs can change while the notification stands, and neither answer is inherited
from the plan: the repo directory is re-stated at the press for the same reason the manifest is. The
`mkdir` behind the write is recursive, so a repo directory that went away would be **created** by the
press rather than written inside. The re-check is the same `repoDirProblem` the read path asks, so
all three of its phrases stop the press ahead of the `mkdir` and are reported through the failure
notification a write error takes. Only the `wx` write's own EEXIST becomes *opened, not written* —
neither an unreadable repo directory nor a `.kubecoder` that is a regular file is ever absorbed into
it.
