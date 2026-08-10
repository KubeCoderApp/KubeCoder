'use strict';

// vscode-free decisions for the environment warning surface (slice 120): what the
// status-bar item shows, what the one-shot startup notification says, what the two
// sync dialogs offer, and how a sync outcome routes. extension.js owns the host
// objects (the StatusBarItem, the messages, the modals) and passes plain data in.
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

// The three sync-mode wire values. Not imported from lib/controller.js — this module
// stays pure (imports nothing) — and requestSync refuses anything outside its own set,
// so a drift between the two literals fails loudly rather than syncing the wrong mode.
const SAFE_SYNC = 'safe-sync';
const PARTIAL_SYNC = 'partial-sync';
const FULL_SYNC = 'full-sync';

const FIRST_DIALOG_BUTTONS = Object.freeze(['Sync', 'Sync & Restart']);
const SECOND_DIALOG_BUTTONS = Object.freeze(['Sync Without Restart', 'Sync & Restart']);

// `Environment.mode`'s recovery value as the wire spells it, and the operator-facing
// word for it — the bot's, so the two surfaces say the same thing.
const RECOVERY_MODE = 'recovery';
const RECOVERY_WORD = 'Recovery mode';

function inRecovery(env) {
  return env.mode === RECOVERY_MODE;
}

// The timestamp the bot's line shape renders: minute precision, UTC, labelled.
function formatTime(time) {
  const parsed = new Date(time);
  const pad = (n) => String(n).padStart(2, '0');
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
function renderIssueLine(issue) {
  let line = issue.severity.charAt(0).toUpperCase() + issue.severity.slice(1) + ': ' + issue.title;
  if (issue.detail) {
    line += ' — ' + issue.detail;
  }
  if (issue.time) {
    line += ' (' + formatTime(issue.time) + ')';
  }
  return line;
}

function severityCounts(issues) {
  let errors = 0;
  for (const issue of issues) {
    if (issue.severity === 'error') {
      errors += 1;
    }
  }
  return { errors, warnings: issues.length - errors };
}

function counted(count, word) {
  return count + ' ' + word + (count === 1 ? '' : 's');
}

// "1 error and 2 warnings" / "2 warnings" / "1 error" — the severity summary has the
// enum's two words to work with and no others.
function severitySummary(issues) {
  const { errors, warnings } = severityCounts(issues);
  const parts = [];
  if (errors > 0) {
    parts.push(counted(errors, 'error'));
  }
  if (warnings > 0) {
    parts.push(counted(warnings, 'warning'));
  }
  return parts.join(' and ');
}

// The standing item's warning presentation, or null for an empty list — null is the
// one decider for "no item": not built at activation, and retired on a re-read that
// returns none. The same function on the same snapshot yields the same presentation,
// which is why an item rebuilt from an unchanged post-sync re-read keeps standing
// unchanged (a sync clears no issue — CT-18).
//
// A recovery environment says so where a normal one counts its severities: the mode is
// the fact the dev needs standing in front of them, and the counts stay one hover away
// in the tooltip. The list is never empty there — a recovery env carries the
// controller's error entry for as long as it is in recovery, pod or no pod.
function warningPresentation(env) {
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

// The in-flight presentation the standing item turns into, in place, for a sync this
// extension started — the built-in sync codicon with its ~spin modifier supplies the
// rotation. No background: the severity colour belongs to the warning presentation.
function syncingPresentation() {
  return {
    text: '$(sync~spin) KubeCoder: syncing',
    tooltip: 'KubeCoder sync in progress',
    backgroundColorId: null,
  };
}

// The one-shot startup notification: the first issue, with the operator's own
// "(+2 more)" form when others exist — the shape is literal, the count varies.
function buildNotification(issues) {
  if (issues.length === 0) {
    return null;
  }
  const others = issues.length - 1;
  return {
    message: renderIssueLine(issues[0]) + (others > 0 ? ' (+' + others + ' more)' : ''),
    button: 'Sync',
  };
}

// The notification's follow-up: its Sync button runs the flow, and every other choice —
// a dismissal, an Escape — fires nothing. The host's thenable is handed in rather than
// consumed in extension.js because extension.js deliberately does not await this chain,
// so a thenable that REJECTS instead of resolving to a dismissal has nothing downstream
// to catch it, activation's own wrapper included. That rejection is routed to onFailure,
// which reports it, rather than left to escape as an unhandled one.
function followNotification(thenable, notification, onSync, onFailure) {
  return Promise.resolve(thenable)
    .then((choice) => {
      if (choice === notification.button) {
        return onSync();
      }
    })
    .catch(onFailure);
}

// The first dialog, always shown on either entry point — there is no pre-sync restart
// signal, so there is nothing to branch on. Its copy stays inside the ruled bounds
// (Q16): a lead line from what the extension holds (name, mode, count and severity,
// statusReason when set), the issues quoted, and the restart explanation. It makes no
// claim about which changes will need a restart or whether one is needed, states no
// pending-change count, and promises no fix — the extension has no way to make any of
// those true. No headless-session warning line (Q15: ruled accepted).
//
// The recovery clause is the mode stated as the fact it is; the restart explanation
// below needs no variant, because a restart is exactly what takes a fixed file out of
// recovery.
function buildFirstDialog(env) {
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
    '"Sync" applies what it can without restarting; ' +
    '"Sync & Restart" applies everything and recreates the environment\'s pod.';
  return { message, detail, buttons: FIRST_DIALOG_BUTTONS };
}

// The second dialog, shown only on a safe-sync refused restart-required. Here the
// refusal itself is the signal, so naming the restart need is grounded. The reason is
// the controller's own class-level prose ("the exposed ports and the secret mappings
// changed") and is rendered verbatim as the clause it is written to be — no consumer
// holds a restart vocabulary of its own, and the controller's closed one is what keeps
// this line bounded. The third choice is the modal's own Cancel: abort fires nothing,
// and the refused sync changed nothing, so there is nothing to re-read for.
function buildSecondDialog(restartReason) {
  let detail = '';
  if (restartReason !== '') {
    detail += 'The restart is needed because ' + restartReason + '.\n\n';
  }
  detail +=
    '"Sync Without Restart" applies everything that does not need the restart and leaves the pod running. ' +
    '"Sync & Restart" applies everything and recreates the pod. ' +
    'Cancel makes no change — the refused sync changed nothing.';
  return {
    message: "The sync was refused: pending configuration changes need the environment's pod recreated.",
    detail,
    buttons: SECOND_DIALOG_BUTTONS,
  };
}

// First dialog: "Sync" issues safe-sync, "Sync & Restart" issues full-sync directly.
// Anything else (Cancel, Escape) is a dismissal and fires nothing.
function modeForFirstChoice(choice) {
  if (choice === FIRST_DIALOG_BUTTONS[0]) {
    return SAFE_SYNC;
  }
  if (choice === FIRST_DIALOG_BUTTONS[1]) {
    return FULL_SYNC;
  }
  return null;
}

// Second dialog: sync → partial-sync, restart → full-sync, abort → nothing.
function modeForSecondChoice(choice) {
  if (choice === SECOND_DIALOG_BUTTONS[0]) {
    return PARTIAL_SYNC;
  }
  if (choice === SECOND_DIALOG_BUTTONS[1]) {
    return FULL_SYNC;
  }
  return null;
}

// A named cause for a failed call, off lib/controller.js's non-ok outcomes. A
// problem's title and detail are operator-facing copy written by the controller; a
// problem decoded without a title falls back to its slug, which is the one member the
// decoder guarantees.
function failureCause(outcome) {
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

// Route a finished sync. Every branch hands back the warning presentation for the
// last-read environment — the sync ended, so the item reverts from syncing on success,
// refusal and failure alike and no terminated branch can leave it spinning (CT-14).
//
// Discrimination is by the problem's type slug, never the status code (the sync route
// answers 409 on two other slugs), AND by the mode that was synced: only a safe-sync's
// restart-required refusal opens the second dialog. That mode gate is the ruled flow,
// not a defence — "Sync & Restart" reaches no second dialog (CT-11) and the second
// dialog's own choices end the flow (CT-13), which is what makes "no third dialog"
// structural here rather than only a property of the controller's refuse-gate.
function afterSyncOutcome(mode, outcome, env) {
  const presentation = warningPresentation(env);
  if (outcome.outcome === 'ok') {
    return { presentation, action: 'reread' };
  }
  if (outcome.outcome === 'problem' && outcome.type === 'restart-required' && mode === SAFE_SYNC) {
    // The reason rides the problem's restartReason extension as prose; read as the bot
    // reads it, defaulting to '' when absent.
    return {
      presentation,
      action: 'second-dialog',
      restartReason: outcome.problem.restartReason || '',
    };
  }
  return { presentation, action: 'report-failure', reason: failureCause(outcome) };
}

module.exports = {
  warningPresentation,
  syncingPresentation,
  buildNotification,
  followNotification,
  buildFirstDialog,
  buildSecondDialog,
  modeForFirstChoice,
  modeForSecondChoice,
  failureCause,
  afterSyncOutcome,
};
