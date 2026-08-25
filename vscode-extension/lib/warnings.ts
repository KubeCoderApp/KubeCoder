// vscode-free decisions for the environment warning surface (slice 120): what the
// status-bar item shows, what the one-shot startup notification says, what the restart
// dialog offers, and what a failed call is called. extension.ts owns the host objects
// (the StatusBarItem, the messages, the modal) and passes plain data in.
//
// Rendering is GENERIC and stays that way: an issue is pure prose — a severity, a
// title, an optional detail, an optional time — with no kind, id or machine-readable
// discriminator, so entries are quoted verbatim, never re-worded or spliced into a
// sentence (titles are not consistently cased across producers), and rendering
// branches on severity and on the presence of the two optional fields and on nothing
// else. The line shape follows the bot's renderer, the one already shown to
// operators: severity word, title, optional detail, optional timestamp.
//
// The environment's MODE is the one thing this surface says in its own voice, and it
// says it off `env.mode` — the declared field (D205) — never off the issue list, whose
// recovery entry is prose like every other and is quoted, not read. The refusal reaches
// the operator through that quoted entry; nothing here re-states or parses it.
//
// The presentation stays inside VS Code's built-in vocabulary (CT-15): the error /
// warning / sync codicons and the two statusBarItem severity backgrounds. No glyph or
// colour vocabulary is invented here.
//
// Both imports below are type-only and emit nothing, so this module still requires
// nothing at all at runtime (docs/module-split.md).

import type { EnvIssue } from '../contracts/contracts';
import type { ControllerRefusal } from './controller';
import type { EnvironmentFrame } from './events';

// The one thing the surface can do about an issue list (slice 152): restart. The
// dialog offers that and nothing else, and the modal's own Cancel is the other answer.
const RESTART_BUTTON = 'Restart';
const RESTART_DIALOG_BUTTONS: readonly string[] = Object.freeze([RESTART_BUTTON]);

// `Environment.mode`'s recovery value as the wire spells it, and the operator-facing
// word for it — the bot's, so the two surfaces say the same thing.
const RECOVERY_MODE = 'recovery';
const RECOVERY_WORD = 'Recovery mode';

// What this surface reads off a pushed environment, projected off the generated
// declaration rather than restated — so a contract rename breaks the compile here. It is
// picked off EnvironmentFrame (lib/events.ts), the frame past that module's parse
// boundary, whose `issues` is required: that is what makes every issue-list read below
// unconditional.
export type PresentedEnvironment = Pick<
  EnvironmentFrame,
  'envId' | 'name' | 'mode' | 'statusReason' | 'setupRunning' | 'issues'
>;

// What the one status-bar item shows. `backgroundColorId` is a built-in ThemeColor id
// for extension.ts to construct, or null for an item that carries no severity colour.
export interface ItemPresentation {
  text: string;
  tooltip: string;
  backgroundColorId: string | null;
}

// The one-shot startup notification's copy and its one button.
export interface IssueNotification {
  message: string;
  button: string;
}

// The restart dialog's copy and its one button. The buttons stay readonly because the
// table they come from is frozen.
export interface RestartDialog {
  message: string;
  detail: string;
  buttons: readonly string[];
}

function inRecovery(env: PresentedEnvironment): boolean {
  return env.mode === RECOVERY_MODE;
}

// The timestamp the bot's line shape renders: minute precision, UTC, labelled.
function formatTime(time: string): string {
  const parsed = new Date(time);
  const pad = (n: number): string => String(n).padStart(2, '0');
  return (
    parsed.getUTCFullYear() +
    '-' +
    pad(parsed.getUTCMonth() + 1) +
    '-' +
    pad(parsed.getUTCDate()) +
    ' ' +
    pad(parsed.getUTCHours()) +
    ':' +
    pad(parsed.getUTCMinutes()) +
    ' UTC'
  );
}

// One issue as one line: "{Severity}: {title} — {detail} ({time})". The severity word
// is the severity itself, capitalized — the enum has exactly two members and this
// invents no third word.
function renderIssueLine(issue: EnvIssue): string {
  let line = issue.severity.charAt(0).toUpperCase() + issue.severity.slice(1) + ': ' + issue.title;
  if (issue.detail) {
    line += ' — ' + issue.detail;
  }
  if (issue.time) {
    line += ' (' + formatTime(issue.time) + ')';
  }
  return line;
}

function severityCounts(issues: EnvIssue[]): { errors: number; warnings: number } {
  let errors = 0;
  for (const issue of issues) {
    if (issue.severity === 'error') {
      errors += 1;
    }
  }
  return { errors, warnings: issues.length - errors };
}

function counted(count: number, word: string): string {
  return count + ' ' + word + (count === 1 ? '' : 's');
}

// "1 error and 2 warnings" / "2 warnings" / "1 error" — the severity summary has the
// enum's two words to work with and no others.
function severitySummary(issues: EnvIssue[]): string {
  const { errors, warnings } = severityCounts(issues);
  const parts: string[] = [];
  if (errors > 0) {
    parts.push(counted(errors, 'error'));
  }
  if (warnings > 0) {
    parts.push(counted(warnings, 'warning'));
  }
  return parts.join(' and ');
}

// The standing item's warning presentation, or null for an empty list.
// The same function on the same snapshot yields the same presentation, which is why an
// item re-presented from an unchanged post-restart state keeps standing unchanged — an
// issue a restart did not clear is still an issue (CT-18).
//
// A recovery environment says so where a normal one counts its severities: the mode is
// the fact the dev needs standing in front of them, and the counts stay one hover away
// in the tooltip. The list is never empty there — a recovery env carries the
// controller's error entry for as long as it is in recovery, pod or no pod.
function warningPresentation(env: PresentedEnvironment): ItemPresentation | null {
  const issues = env.issues;
  if (issues.length === 0) {
    return null;
  }
  const { errors } = severityCounts(issues);
  return {
    text:
      (errors > 0 ? '$(error) ' : '$(warning) ') +
      'KubeCoder: ' +
      (inRecovery(env) ? RECOVERY_WORD : severitySummary(issues)),
    tooltip: issues.map(renderIssueLine).join('\n'),
    backgroundColorId:
      errors > 0 ? 'statusBarItem.errorBackground' : 'statusBarItem.warningBackground',
  };
}

// The presentation for an environment whose advisory setup sequence is still running —
// `Environment.setupRunning`, the controller's own answer, which is what lets a window
// that attaches mid-setup show this without having seen it start (slice 164). The same
// built-in sync codicon with its ~spin modifier the restarting state uses, and no
// background: nothing is being reported, so no severity colour belongs on it.
function setupRunningPresentation(): ItemPresentation {
  return {
    text: '$(sync~spin) KubeCoder: setup running',
    tooltip: 'KubeCoder setup in progress',
    backgroundColorId: null,
  };
}

// What the one status-bar item shows for a pushed environment, or null for no item at
// all — the one decider for "no item": not built on a frame that yields none, and
// retired on one.
//
// Issues take precedence over a running setup. The issue list is the thing the operator
// can act on and the item is the only live way into the restart flow, so a setup spinner
// never stands in front of it; a setup that is still running while something is already
// wrong is the less urgent half. That leaves the setup presentation exactly one state to
// own: an environment reporting nothing at all, which built no item before this.
export function itemPresentation(env: PresentedEnvironment): ItemPresentation | null {
  const warning = warningPresentation(env);
  if (warning) {
    return warning;
  }
  return env.setupRunning ? setupRunningPresentation() : null;
}

// The in-flight presentation the standing item turns into, in place, for a restart this
// extension started — the built-in sync codicon with its ~spin modifier supplies the
// rotation. No background: the severity colour belongs to the warning presentation.
export function restartingPresentation(): ItemPresentation {
  return {
    text: '$(sync~spin) KubeCoder: restarting',
    tooltip: 'KubeCoder restart in progress',
    backgroundColorId: null,
  };
}

// The one-shot startup notification: the first issue, with the operator's own
// "(+2 more)" form when others exist — the shape is literal, the count varies.
export function buildNotification(issues: EnvIssue[]): IssueNotification | null {
  if (issues.length === 0) {
    return null;
  }
  const others = issues.length - 1;
  return {
    message: renderIssueLine(issues[0]) + (others > 0 ? ' (+' + others + ' more)' : ''),
    button: RESTART_BUTTON,
  };
}

// The notification's follow-up: its Restart button runs the flow, and every other
// choice — a dismissal, an Escape — fires nothing. The host's thenable is handed in
// rather than consumed in extension.ts because extension.ts deliberately does not await
// this chain, so a thenable that REJECTS instead of resolving to a dismissal has nothing
// downstream to catch it, activation's own wrapper included. That rejection is routed to
// onFailure, which reports it, rather than left to escape as an unhandled one.
export function followNotification(
  thenable: Thenable<string | undefined>,
  notification: IssueNotification,
  onRestart: () => void | Promise<void>,
  onFailure: (err: unknown) => void
): Promise<void> {
  return Promise.resolve(thenable)
    .then((choice) => {
      if (choice === notification.button) {
        return onRestart();
      }
    })
    .catch(onFailure);
}

// The one dialog, shown on either entry point. Its copy stays inside the ruled bounds
// (Q16): a lead line from what the extension holds (name, mode, count and severity,
// statusReason when set), the issues quoted, and what the restart does. It states no
// pending-change count and promises no fix — the extension has no way to make either
// true. No headless-session warning line (Q15: ruled accepted).
//
// The recovery clause is the mode stated as the fact it is; the explanation below needs
// no variant, because a restart is exactly what takes a fixed file out of recovery.
//
// The last sentence is this slice's headline UX said once, where the dev decides: the
// controller re-reads and composes BEFORE it stops anything, so a bad config costs a
// refusal rather than the pod they are working in.
export function buildRestartDialog(env: PresentedEnvironment): RestartDialog {
  let message =
    'Environment "' +
    (env.name || env.envId) +
    (inRecovery(env) ? '" is in recovery mode and reports ' : '" reports ') +
    severitySummary(env.issues);
  if (env.statusReason) {
    message += ' — ' + env.statusReason;
  }
  message += '.';
  const detail =
    env.issues.map(renderIssueLine).join('\n') +
    '\n\n' +
    'Clearing these warnings needs the environment restarted. ' +
    '"Restart" re-reads the configuration and recreates the environment\'s pod. ' +
    'An invalid configuration is refused with its error and the environment keeps running.';
  return { message, detail, buttons: RESTART_DIALOG_BUTTONS };
}

// Only the Restart button restarts; anything else (Cancel, Escape, a dismissal) fires
// nothing, and nothing ran, so there is nothing to re-read for either.
export function restartConfirmed(choice: string | undefined): boolean {
  return choice === RESTART_BUTTON;
}

// A named cause for a failed call, off lib/controller.ts's non-ok outcomes. A
// problem's title and detail are operator-facing copy written by the controller; a
// problem decoded without a title falls back to its slug, which is the one member the
// decoder guarantees — the declared shape says what the controller promises, not what
// the socket delivered, so both fields are read as the parse boundary left them.
export function failureCause(outcome: ControllerRefusal): string {
  if (outcome.outcome === 'problem') {
    const problem = outcome.problem;
    const title = typeof problem.title === 'string' && problem.title !== '' ? problem.title : outcome.type;
    if (typeof problem.detail === 'string' && problem.detail !== '') {
      return title + ' — ' + problem.detail;
    }
    return title;
  }
  return outcome.reason;
}
