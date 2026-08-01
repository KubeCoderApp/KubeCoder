# The command palette surface

Everything the extension puts on F1. Eight entries, each declared in `package.json` under
`contributes.commands` and registered in `activate`, unconditionally:

| Palette entry | Command id | What it does |
| --- | --- | --- |
| KubeCoder: Restore Session Terminals | `kubecoder.restoreSessions` | re-runs the boot restore ([restore-flow.md](restore-flow.md)) |
| KubeCoder: Start Claude Session | `kubecoder.startSession` | a panel running `kc session --ui --attach --omit-current-folder` in the work root |
| KubeCoder: Setup Project | `kubecoder.projectSetup` | `kc project setup` in the env's primary repo |
| KubeCoder: Build Project | `kubecoder.projectBuild` | `kc project build`, likewise |
| KubeCoder: Test Project | `kubecoder.projectTest` | `kc project test`, likewise |
| KubeCoder: Lint Project | `kubecoder.projectLint` | `kc project lint`, likewise |
| KubeCoder: List Project Components | `kubecoder.projectList` | `kc project list`, likewise |
| KubeCoder: Project Info | `kubecoder.projectInfo` | `kc project info`, likewise |

They are **commands, not tasks**: the extension registers no `TaskProvider` and contributes no
`taskDefinitions`, so none of this is reachable through "Tasks: Run Task" — and nothing is written
into a repository's `.vscode/` to make it reachable (D073,
[worker/docs/binary-modes.md](../../worker/docs/binary-modes.md#no-vs-code-tasks)). Each id is stated
twice, in `package.json` and in `lib/commands.js`, and a mismatch would resolve the palette entry to
nothing rather than failing loudly, so the test suite asserts the shipped manifest against the
registered constants — and asserts the absence of the task surface with it.

Every handler is registered at activation and does its own work at **invocation**. Nothing is cached
and no precondition is evaluated at startup, which is why there is no `commandPalette` `when`-clause,
no context key and no `FileSystemWatcher`: a repository that becomes runnable after the window opened
needs no detection. The handlers are also deliberately **unguarded** — the project ones return their
promise uncaught — because they run long after activation, so a failure is the command's own error to
report rather than something the never-throw activation posture should swallow.

## Two launch models, on purpose

The entries do not all open their panel the same way, and the split is an **operator ruling** rather
than an inconsistency to tidy up:

| | Start Claude Session | the six `kc project` verbs |
| --- | --- | --- |
| opened by | `runLaunchedCommand` | `runShellCommand` |
| options builder | `buildLaunchedCommandOptions` | `buildShellCommandOptions` |
| descriptor carries | `shellPath` + `shellArgs` | `commandLine` |
| the panel's process | `kc` itself | a shell the line is sent into |
| when the command exits | the panel **closes** | the panel **stays**, output readable |

**Start Claude Session takes the terminal.** Its command is the panel's own process, the same model
`openPanel` uses for a session panel ([panel-lifecycle.md](panel-lifecycle.md)) — no shell, so the
argv reaches `kc` unsplit and unquoted, nothing lands in `~/.bash_history`, and leaving the session
closes the tab instead of dropping the operator at a prompt in a panel they never asked for. Slice
107 shipped this one shell-hosted; the leftover terminal is what the operator ruled against.

**The `kc project` verbs keep their shell**, because a build's output has to stay readable after the
build ends — cancel out of a run or watch one fail, and a launched process would take the panel and
the output with it. The shell is not the right instrument for that, though: a **VS Code task** is,
and moving these verbs onto one is a change of its own — Triage #396, which keeps the F1 entry as the
entry point and adds task presentation and problem matchers behind it. Until that lands, the shell is
what keeps the output on screen, and it should be read as an interim rather than a settled design.

Both panels take focus, since the operator just picked the entry out of the palette. `isTransient:
true` and the absent `name` hold for both exactly as they do for session panels, and neither injects
anything into `env` — which has a cost, below.

### A session started here is invisible to the double-open guard

The panel carries no `KUBECODER_VSCODE_SESSION_NAME`, so the identity every dedup step keys on reads
as `''`. Running **KubeCoder: Restore Session Terminals** after starting a session this way therefore
opens a *second* panel onto it, and a second tmux client with it.

The extension cannot close that today: the picker chooses which session `kc` starts, and `--attach`
suppresses the open-session emit, so there is no name to inject. The suppressed emit is not what
leaves the gap — the restore path enumerates `GET /local/sessions` rather than running on signals, so
it finds the session regardless.

## Starting a session

The line is `kc session --ui --attach --omit-current-folder`, and the working directory is the
terminal's — the **work root**, from `KUBECODER_WORK_ROOT` with `/work` as the default, the same
resolution the worker applies. The command line carries no `--cwd`, on the operator's ruling: `--cwd`
would aim the picker's New tab at the work root and put back the very row `--omit-current-folder`
drops, since the work root is not a repository anyone starts a session in.

`--attach` makes the panel the session: the emit is suppressed and `kc` attaches in place.

## The `kc project` verbs

**Where they run.** The env's **primary repo** — `repoDirs[0]` from the environment manifest, joined
onto the work root. The manifest is read at every invocation from `KUBECODER_ENV_JSON` (default
`/etc/kubecoder/env.json`), and `repoDirs` entries are bare directory *names*, so the join is not
optional: unjoined, the commands would resolve against whatever directory the extension host happens
to sit in. That the first entry is the primary repo holds by construction — the controller composes
`repo_dirs` as the primary entry plus the manifest's extras. It is **not** `workspaceFolders[0]`.

The command lines carry the bare verb and nothing else: no `--project`, no `-v`. `kc project` resolves
its manifest against the process working directory with no upward tree-walk
([worker/docs/project.md](../../worker/docs/project.md)), so the cwd *is* the component selection, and
the palette has no way to ask for a narrower one.

**When there is no primary repo to run in** — an unreadable or malformed `env.json`, a `repoDirs` that
is absent or empty (both legal), or a first entry naming a directory that is not on disk — the command
reports that in one notification and runs nothing. It invents no fallback directory: with no primary
repo there is no directory these commands could honestly run in. The on-disk check is load-bearing
rather than defensive — it is what keeps the create-offer below from *creating* the repository
directory it was only meant to write inside, which no later `kc env sync` would heal.

**The guard set mirrors the verbs' own exit codes**, and is not a policy choice made here: `setup`,
`build`, `test`, `lint` and `list` exit 1 on an absent `.kubecoder/project.yaml`, so those five check
for it first; `info` reports that state itself and exits 0, so it runs ungated and says its own piece.
The check is a plain existence stat — no YAML parsing.

### The absent-manifest offer

A repository with no `.kubecoder/project.yaml` is the **common** case, not an edge case, so the five
guarded verbs report it with a button rather than a bare failure: the notification names the file and
the verb that wanted it, and offers to create one. Only that button writes — every other resolution,
a dismissal included, yields nothing and touches no tree.

Accepting writes a starter manifest and opens it in the editor. The file is **entirely comments**,
which `kc project` reads as a valid manifest with no components, so it configures nothing and claims
nothing: it is a place to start, and it says so in its own text. It is written with `wx`, so a
manifest that appeared between the check and the press is *opened, not overwritten*.
