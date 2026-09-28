// The vscode-free half of the palette command surface (slice 107, R4 and R5): which
// command a palette entry runs, the directory it runs in, and the createTerminal options
// or task fields that host it. Plain data in, plain data out — unit-assertable with no VS
// Code host. The `kc project` verbs' precondition and its create-offer live next door in
// lib/project.ts, which is the half that touches the filesystem.
//
// The entries here split across the two launch models, and the split is the operator's
// ruling rather than a symmetry worth restoring:
//
//   - **Start Claude Session takes the terminal.** The command is the panel's OWN process
//     (shellPath/shellArgs), the same model as a session panel (docs/panel-lifecycle.md),
//     so leaving the session closes the tab instead of dropping the operator at a prompt
//     in a panel they did not ask for. That was the whole point of the entry.
//   - **The `kc project` verbs run as a VS Code task** (slice 131, R1), because a build's
//     output has to stay readable after it exits and a launched process takes its panel
//     and its output with it. A task terminal outlives its command, which is the whole
//     reason these verbs are tasks rather than panels.
//
// So the two shapes below are deliberately different: a launched descriptor carries
// shellPath + shellArgs and is handed to createTerminal, a task descriptor carries the
// operator's ruled task fields and is handed to vscode.tasks.executeTask. Neither is a
// fallback for the other.
//
// The two lifecycle verbs — Stop (slice 152) and Restart (slice 174) — run neither: each
// is a controller call, so what they contribute here is their modal's copy and the
// button→act mapping, and extension.ts owns the calls themselves.
//
// The `vscode` names below are reached by `import type`, which erases: nothing here
// requires the host module, and the two enum members and the icon still cross the seam
// as values the caller constructs (docs/module-split.md).

import type {
  TaskPanelKind,
  TaskPresentationOptions,
  TaskRevealKind,
  Terminal,
  TerminalOptions,
  ThemeIcon,
} from 'vscode';

import type { Environment } from '../contracts/contracts';

// The work root, read from the pod-spec env var rather than hard-coded: it is what the
// worker resolves (`worker/internal/config/config.go`), and the same default.
export const WORK_ROOT_ENV_VAR = 'KUBECODER_WORK_ROOT';
export const DEFAULT_WORK_ROOT = '/work';

// Registered in extension.ts and contributed in package.json under this exact id; the
// two must agree or the palette entry resolves to nothing.
export const START_SESSION_COMMAND = 'kubecoder.startSession';

// A bare name resolved off PATH, never an absolute path — the same choice, for the same
// reason, as the attach executable in lib/plan.ts: the controller sets PATH as a pod-spec
// env entry leading with the worker mount root, so hard-coding that root here would add a
// use outside the one place that owns it (docs/panel-lifecycle.md).
export const KC_EXECUTABLE = 'kc';

// `--attach` attaches in place instead of asking a window to open a panel, so the panel
// this command opens IS the session. It no longer suppresses the open-session emit here:
// the launch id injected below (slice 131, R2) turns that emit back on, and the frame it
// carries is how this panel reports which session its picker landed on.
// `--omit-current-folder` leaves the work root itself off
// the New tab — the panel runs standing in it, and the work root is not a repo anyone
// starts a session in. The working directory is the terminal's, never `--cwd` (the R4
// ruling): the flag would put a picker row back that the command deliberately drops.
//
// An argument VECTOR, not a line: it reaches the process as its own argv, so no shell
// word-splitting or quoting layer sits between this table and `kc`.
export const START_SESSION_ARGS: readonly string[] = Object.freeze([
  'session',
  '--ui',
  '--attach',
  '--omit-current-folder',
]);

// The env var carrying this panel's launch id into the `kc` it runs (slice 131, R2),
// which puts it on the open-session signal it emits. It is lib/terminal.ts's
// KUBECODER_VSCODE_SESSION_NAME mechanism on the panel whose session name is not known
// until `kc` reports it: injected on create, read straight back off
// Terminal.creationOptions, and read by nothing else. The shared KUBECODER_VSCODE_
// prefix marks it as injected-by-this-extension (D106), like the window id's.
export const LAUNCH_ID_ENV_VAR = 'KUBECODER_VSCODE_LAUNCH_ID';

// The launched panel's descriptor: what the command runs, where, and the id that names
// this press. Not a wire shape — it is this module's own hand-off to extension.ts.
export interface LaunchedCommandSpec {
  cwd: string;
  shellPath: string;
  shellArgs: string[];
  launchId: string;
}

// One `kc project` palette entry, as the table below spells it.
export interface ProjectCommandSpec {
  id: string;
  title: string;
  verb: string;
  guarded: boolean;
}

// The task descriptor handed to extension.ts, which turns it into a vscode.Task.
export interface ProjectTaskSpec {
  label: string;
  type: string;
  source: string;
  command: string;
  cwd: string;
}

// A modal's copy and its one button. The buttons stay readonly because the tables they
// come from are frozen.
export interface ConfirmDialog {
  message: string;
  detail: string;
  buttons: readonly string[];
}

// The identity a lifecycle modal names, and NOT the environment record: it is the
// two-member projection extension.ts builds — the display name as the last pushed frame
// carried it, and this pod's own env id. Picked off the generated Environment so the
// name's nullability is the wire's rather than a guess.
export type EnvironmentIdentity = Pick<Environment, 'envId' | 'name'>;

export function resolveWorkRoot(env: NodeJS.ProcessEnv | undefined): string {
  const root = env ? env[WORK_ROOT_ENV_VAR] : undefined;
  return typeof root === 'string' && root.length > 0 ? root : DEFAULT_WORK_ROOT;
}

// `launchId` is minted per invocation by the caller (lib/window.ts mintLaunchId) rather
// than here, so this stays a pure function of its inputs.
export function startSessionCommand(
  env: NodeJS.ProcessEnv | undefined,
  launchId: string
): LaunchedCommandSpec {
  return {
    cwd: resolveWorkRoot(env),
    shellPath: KC_EXECUTABLE,
    shellArgs: START_SESSION_ARGS.slice(),
    launchId,
  };
}

// One palette entry per `kc project` verb (R5). `guarded` is the verb's own behaviour on
// an absent `.kubecoder/project.yaml`, not a policy choice here: the five execution and
// listing verbs exit 1 on it (projectcli.go RunVerb, introspect.go RunList), so the
// command reports the absent manifest itself and offers to create one. `info` is the one
// verb that reports that state on stdout and exits 0 (introspect.go RunInfo), so it runs
// ungated and says its own piece.
//
// Every id here is contributed in package.json under the same title; the two must agree
// or the palette entry resolves to nothing.
export const PROJECT_COMMANDS: readonly ProjectCommandSpec[] = Object.freeze([
  { id: 'kubecoder.projectSetup', title: 'KubeCoder: Setup Project', verb: 'setup', guarded: true },
  { id: 'kubecoder.projectBuild', title: 'KubeCoder: Build Project', verb: 'build', guarded: true },
  { id: 'kubecoder.projectTest', title: 'KubeCoder: Test Project', verb: 'test', guarded: true },
  { id: 'kubecoder.projectLint', title: 'KubeCoder: Lint Project', verb: 'lint', guarded: true },
  {
    id: 'kubecoder.projectList',
    title: 'KubeCoder: List Project Components',
    verb: 'list',
    guarded: true,
  },
  { id: 'kubecoder.projectInfo', title: 'KubeCoder: Project Info', verb: 'info', guarded: false },
].map((spec) => Object.freeze(spec)));

// F1 → "KubeCoder: Stop Environment" (slice 152, R4). One of the two lifecycle verbs on
// the palette, and the only one that ends the pod for good — which is why it asks first
// (R5: the confirmation is VS Code's, and `kc env stop` has none).
//
// The copy and the button live here, with the id and title, so the whole decision is
// assertable with no host; extension.ts owns the showWarningMessage call and the POST.
// The id is contributed in package.json under this exact title, like every entry above.
export const STOP_COMMAND = 'kubecoder.stopEnvironment';
export const STOP_COMMAND_TITLE = 'KubeCoder: Stop Environment';
export const STOP_BUTTON = 'Stop';
const STOP_DIALOG_BUTTONS: readonly string[] = Object.freeze([STOP_BUTTON]);

// `env` is the identity the caller holds: the display name as the last pushed environment
// record carried it (so a rename shows) and the pod's own env id as the fallback when no
// name is set — the same fallback the warning dialog's lead line takes.
export function buildStopDialog(env: EnvironmentIdentity): ConfirmDialog {
  return {
    message: 'Stop environment "' + (env.name || env.envId) + '"?',
    detail:
      "Stopping shuts the environment's pod down: this window loses its connection and " +
      'the sessions running in the pod end. The environment stays stopped until it is ' +
      'started again.\n\n' +
      'Cancel makes no change.',
    buttons: STOP_DIALOG_BUTTONS,
  };
}

// Only the Stop button stops; Cancel, Escape and a dismissal all fire nothing.
export function stopConfirmed(choice: string | undefined): boolean {
  return choice === STOP_BUTTON;
}

// F1 → "KubeCoder: Restart Environment" (slice 174, R1). Stop's twin, shaped the same way
// and for the same reason: a controller call with a modal in front of it, its copy and
// button here and its POST in extension.ts.
//
// It is a second entry rather than a way into the warning surface's restart flow, which
// refuses outright unless a standing issue list exists — a healthy environment is
// exactly when the operator reaches for this. Nothing here touches that flow's dialog,
// its in-flight guard or its status-bar state.
export const RESTART_COMMAND = 'kubecoder.restartEnvironment';
export const RESTART_COMMAND_TITLE = 'KubeCoder: Restart Environment';
export const RESTART_BUTTON = 'Restart';
const RESTART_DIALOG_BUTTONS: readonly string[] = Object.freeze([RESTART_BUTTON]);

// `env` is the identity the caller holds, the same shape and the same fallback as
// buildStopDialog's: the display name off the pushed environment record, the pod's own
// env id when no name is set.
export function buildRestartCommandDialog(env: EnvironmentIdentity): ConfirmDialog {
  return {
    message: 'Restart environment "' + (env.name || env.envId) + '"?',
    detail:
      "Restarting re-reads the environment's configuration and recreates its pod: this " +
      'window loses its connection and the sessions running in the pod end. An invalid ' +
      'configuration is refused with its error and the environment keeps running.\n\n' +
      'Cancel makes no change.',
    buttons: RESTART_DIALOG_BUTTONS,
  };
}

// Only the Restart button restarts; Cancel, Escape and a dismissal all fire nothing.
export function restartCommandConfirmed(choice: string | undefined): boolean {
  return choice === RESTART_BUTTON;
}

// The one command the DESKTOP extension invokes here (slice 181, R27). Both extensions run
// in the same window and a window has ONE command registry across its two extension hosts,
// so a `kubecoder.` id registered in the pod is reachable from a `ui` extension by
// `executeCommand` and VS Code routes the call across the hosts.
//
// It takes the session's NAME and nothing else: the cwd the panel attaches in is resolved
// here, off the worker's own localhost list, so a caller cannot ask for a panel in a folder
// the session does not run in. It is contributed in package.json under this title and hidden
// from the palette there, because a command that needs an argument has none at F1.
export const OPEN_SESSION_PANEL_COMMAND = 'kubecoder.openSessionPanel';
export const OPEN_SESSION_PANEL_COMMAND_TITLE = 'KubeCoder: Open Session Panel';

// The built-in `shell` task type, never a contributed one: no `taskDefinitions` block is
// contributed and no TaskProvider is registered, so these tasks exist for the duration of
// a run and nothing appears under "Tasks: Run Task".
const PROJECT_TASK_TYPE = 'shell';

// The Task constructor requires a source; it has no `tasks.json` counterpart. It is what
// the task UI prefixes the label with, so it names the extension rather than the verb.
const PROJECT_TASK_SOURCE = 'KubeCoder';

// The operator's ruled task definition as plain data, minus the two members that are
// `vscode` values (the presentation kinds — see the seam below).
//
// The bare verb and nothing else: no `--project` selection (the palette has no way to ask
// for one) and no `-v`. The working directory is the task's, as it is the terminal's for
// the session command — `kc project` resolves its manifest relative to the process cwd
// with no upward tree-walk, so the cwd IS the repo selection.
//
// The label doubles as the identity `panel: dedicated` keys terminal reuse on, so it has
// to differ per verb or a `test` run would land in the `build` verb's panel.
export function projectTask(verb: string, repoDir: string): ProjectTaskSpec {
  const command = 'kc project ' + verb;
  return {
    label: command,
    type: PROJECT_TASK_TYPE,
    source: PROJECT_TASK_SOURCE,
    command,
    cwd: repoDir,
  };
}

// What the log line says a launched panel is running. Display only — nothing executes
// this string, which is the whole point of carrying an argv vector, so it is free to be
// plain.
export function describeCommand(spec: LaunchedCommandSpec): string {
  return [spec.shellPath].concat(spec.shellArgs).join(' ');
}

// The launched model, for Start Claude Session. shellPath/shellArgs make the command the
// panel's own process: no shell is created, so nothing is typed anywhere, nothing reaches
// ~/.bash_history, and the panel closes when the command exits. It is buildTerminalOptions'
// model (lib/terminal.ts), reached from a different descriptor.
//
// isTransient: true keeps VS Code from reviving the panel as a dead shell across a
// window reload — the same opt-out session panels take (EX-09).
//
// No `name`: the tab is free to render the live OSC title once Claude is attached, the
// same reason buildTerminalOptions passes none.
//
// `env` carries the launch id and nothing else (slice 131, R2). There is no session
// name to inject — the picker inside the panel decides which session it lands on — so
// the id goes in instead, and the frame `kc` emits carrying it back is what gives this
// panel an identity for the double-open guard. Without it, running
// `KubeCoder: Restore Session Terminals` afterwards opened a second panel on the same
// session, and a second tmux client with it.
//
// The id is trusted as proof that the emitting `kc` IS this panel's process, so it must
// not reach one this extension did not launch: it rides the panel's own env block here,
// never the window-wide EnvironmentVariableCollection the window id uses, which would
// hand it to every terminal in the window.
//
// strictEnv is deliberately NOT set here either — see lib/terminal.ts for what setting
// it would silently undo (the window-id injected through the extension's
// EnvironmentVariableCollection).
export function buildLaunchedCommandOptions(
  spec: LaunchedCommandSpec,
  iconPath: ThemeIcon
): TerminalOptions {
  return {
    cwd: spec.cwd,
    shellPath: spec.shellPath,
    shellArgs: spec.shellArgs,
    iconPath,
    isTransient: true,
    env: { [LAUNCH_ID_ENV_VAR]: spec.launchId },
  };
}

// The read-back half of the identity above: the launch id of a panel this command
// opened, or '' for every other terminal — the same '' answer, for the same reason, as
// lib/terminal.ts sessionNameOfTerminal.
//
// Reading it off the LIVE terminal set is what keeps a session name recorded through
// this channel only as live as its panel: a closed panel's id is in no live terminal,
// so nothing recorded against it is counted and no later frame is recorded against it.
//
// `creationOptions` is the union of the two terminal kinds and only a shell terminal's
// half carries `env`, so the read narrows to it: a pty-backed terminal is never one of
// this extension's panels and answers '' like any other.
export function launchIdOfTerminal(terminal: Terminal | undefined): string {
  const options = terminal && terminal.creationOptions;
  const env = options && 'env' in options ? options.env : undefined;
  const id = env && env[LAUNCH_ID_ENV_VAR];
  return typeof id === 'string' ? id : '';
}

// The task model's other half, for the `kc project` verbs: the ruled presentation, with
// the two enum values passed in because only extension.ts may construct them (the seam
// pattern, docs/module-split.md) — which keeps the whole shape assertable with no host.
//
// `panel: dedicated` gives each verb a terminal of its own that the next run of that verb
// reuses; `showReuseMessage: false` keeps the "Terminal will be reused" banner off the
// output the operator is reading.
export function buildProjectTaskPresentation(
  panelKind: TaskPanelKind,
  revealKind: TaskRevealKind
): TaskPresentationOptions {
  return {
    panel: panelKind,
    reveal: revealKind,
    focus: true,
    showReuseMessage: false,
  };
}
