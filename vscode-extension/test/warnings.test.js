'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const {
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
} = require('../lib/warnings');

// Real producer prose, on purpose: the casing is NOT uniform across producers — the
// lifecycle producers write lowercase-initial titles, the read-time producers sentence
// case — and the rendering must quote both verbatim rather than splice or re-case.
const ERROR_FULL = {
  severity: 'error',
  title: "The environment's pod failed",
  detail: 'exit code 137',
  time: '2026-07-01T12:30:00Z',
};
const WARNING_DETAIL_ONLY = {
  severity: 'warning',
  title: 'Leftover repository copies',
  detail: 'run Cleanup to remove them',
};
const WARNING_TIME_ONLY = {
  severity: 'warning',
  title: "the environment's pod went away",
  time: '2026-06-30T08:05:00+00:00',
};
const WARNING_BARE = { severity: 'warning', title: 'Pod restarted' };

const FOUR_ISSUES = [ERROR_FULL, WARNING_DETAIL_ONLY, WARNING_TIME_ONLY, WARNING_BARE];

// The snapshot the presentation functions read: the issue list and the declared mode,
// as the wire spells it. Every call site names its mode rather than leaning on a
// default, because the mode is what the surface's own words come from.
function normalEnv(issues) {
  return {
    envId: 'kubecodertestrepo-a1b2c3',
    name: 'backend',
    statusReason: null,
    mode: 'normal',
    issues,
  };
}

function recoveryEnv(issues) {
  return { ...normalEnv(issues), mode: 'recovery' };
}

const NORMAL_ENV = normalEnv(FOUR_ISSUES);

const ERROR_FULL_LINE = "Error: The environment's pod failed — exit code 137 (2026-07-01 12:30 UTC)";
const WARNING_DETAIL_ONLY_LINE = 'Warning: Leftover repository copies — run Cleanup to remove them';
const WARNING_TIME_ONLY_LINE = "Warning: the environment's pod went away (2026-06-30 08:05 UTC)";
const WARNING_BARE_LINE = 'Warning: Pod restarted';

// ---------------------------------------------------------------------------
// The status-bar warning presentation (CT-05, CT-06, CT-15). The tooltip rows cover
// both severities and every combination of the two optional fields, and the mixed
// title casing above proves entries stay verbatim lines — never a spliced sentence.
// ---------------------------------------------------------------------------

test('warningPresentation renders every issue as its own verbatim line', () => {
  assert.deepStrictEqual(warningPresentation(NORMAL_ENV), {
    text: '$(error) KubeCoder: 1 error and 3 warnings',
    tooltip: [
      ERROR_FULL_LINE,
      WARNING_DETAIL_ONLY_LINE,
      WARNING_TIME_ONLY_LINE,
      WARNING_BARE_LINE,
    ].join('\n'),
    backgroundColorId: 'statusBarItem.errorBackground',
  });
});

test('a warnings-only list gets the warning codicon and background, singular count', () => {
  assert.deepStrictEqual(warningPresentation(normalEnv([WARNING_DETAIL_ONLY])), {
    text: '$(warning) KubeCoder: 1 warning',
    tooltip: WARNING_DETAIL_ONLY_LINE,
    backgroundColorId: 'statusBarItem.warningBackground',
  });
});

test('an errors-only list gets the error codicon and background', () => {
  assert.deepStrictEqual(warningPresentation(normalEnv([ERROR_FULL])), {
    text: '$(error) KubeCoder: 1 error',
    tooltip: ERROR_FULL_LINE,
    backgroundColorId: 'statusBarItem.errorBackground',
  });
});

test('an empty list builds no item — at activation and as the post-re-read retire', () => {
  assert.strictEqual(warningPresentation(normalEnv([])), null);
});

// CT-18 — a sync clears no issue, so the post-sync re-read routinely returns the same
// list. The rebuilt presentation is identical and non-null: the item KEEPS STANDING
// after a successful sync, and that is the correct state, not a failed one.
test('a re-read returning the same issues after a successful sync keeps the item standing', () => {
  const before = warningPresentation(NORMAL_ENV);
  const after = warningPresentation(
    normalEnv([
      { ...ERROR_FULL },
      { ...WARNING_DETAIL_ONLY },
      { ...WARNING_TIME_ONLY },
      { ...WARNING_BARE },
    ])
  );
  assert.notStrictEqual(after, null);
  assert.deepStrictEqual(after, before);
});

test('syncingPresentation is the built-in spinning sync codicon, in place, no background', () => {
  assert.deepStrictEqual(syncingPresentation(), {
    text: '$(sync~spin) KubeCoder: syncing',
    tooltip: 'KubeCoder sync in progress',
    backgroundColorId: null,
  });
});

// ---------------------------------------------------------------------------
// The startup notification (CT-07): first issue, "(+N more)" present, absent and
// correctly counted — the operator's literal form with the count varying.
// ---------------------------------------------------------------------------

test('one issue notifies with no suffix', () => {
  assert.deepStrictEqual(buildNotification([WARNING_BARE]), {
    message: WARNING_BARE_LINE,
    button: 'Sync',
  });
});

test('two issues notify the first with (+1 more)', () => {
  assert.deepStrictEqual(buildNotification([ERROR_FULL, WARNING_BARE]), {
    message: ERROR_FULL_LINE + ' (+1 more)',
    button: 'Sync',
  });
});

test('three issues notify with the operator\'s own "(+2 more)" form', () => {
  assert.deepStrictEqual(buildNotification([WARNING_BARE, ERROR_FULL, WARNING_DETAIL_ONLY]), {
    message: WARNING_BARE_LINE + ' (+2 more)',
    button: 'Sync',
  });
});

test('four issues count (+3 more)', () => {
  assert.strictEqual(buildNotification(FOUR_ISSUES).message, ERROR_FULL_LINE + ' (+3 more)');
});

test('an empty list fires no notification', () => {
  assert.strictEqual(buildNotification([]), null);
});

// ---------------------------------------------------------------------------
// The notification's follow-up. The fixtures are shaped like what the host actually
// hands back — a Thenable with a two-argument `then`, not a native promise — and the
// rejection arm is asserted here because extension.js does not await the chain, so
// nothing downstream would catch it.
// ---------------------------------------------------------------------------

const NOTIFICATION = { message: WARNING_BARE_LINE, button: 'Sync' };

function resolvingThenable(choice) {
  return { then: (onChoice) => onChoice(choice) };
}

function rejectingThenable(err) {
  return { then: (onChoice, onError) => onError(err) };
}

test('the notification Sync press runs the flow', async () => {
  const calls = [];
  await followNotification(
    resolvingThenable('Sync'),
    NOTIFICATION,
    () => {
      calls.push('flow');
      return Promise.resolve();
    },
    (err) => calls.push(err)
  );
  assert.deepStrictEqual(calls, ['flow']);
});

test('a dismissed notification runs nothing', async () => {
  const calls = [];
  for (const choice of [undefined, 'Not the button']) {
    await followNotification(
      resolvingThenable(choice),
      NOTIFICATION,
      () => calls.push('flow'),
      (err) => calls.push(err)
    );
  }
  assert.deepStrictEqual(calls, []);
});

// The await IS the assertion: with no rejection handler this settles as a rejection —
// the unhandled one a detached chain produces in the extension host.
test('a rejecting notification thenable is reported, never left unhandled', async () => {
  const err = new Error('the message host went away');
  const failures = [];
  let ran = false;
  await followNotification(
    rejectingThenable(err),
    NOTIFICATION,
    () => {
      ran = true;
    },
    (cause) => failures.push(cause)
  );
  assert.deepStrictEqual(failures, [err]);
  assert.strictEqual(ran, false);
});

// ---------------------------------------------------------------------------
// First-dialog copy (CT-09, CT-10): the lead line with and without statusReason, both
// severities represented, the issues quoted, the restart explanation unconditional —
// and the negative assertions on the four forbidden claims and the headless line.
// ---------------------------------------------------------------------------

const RESTART_EXPLANATION =
  'Clearing these warnings needs the environment restarted. ' +
  '"Sync" applies what it can without restarting; ' +
  '"Sync & Restart" applies everything and recreates the environment\'s pod.';

test('first dialog lead line without statusReason, issues quoted, restart explanation', () => {
  assert.deepStrictEqual(
    buildFirstDialog(NORMAL_ENV),
    {
      message: 'Environment "backend" reports 1 error and 3 warnings.',
      detail:
        [ERROR_FULL_LINE, WARNING_DETAIL_ONLY_LINE, WARNING_TIME_ONLY_LINE, WARNING_BARE_LINE].join(
          '\n'
        ) +
        '\n\n' +
        RESTART_EXPLANATION,
      buttons: ['Sync', 'Sync & Restart'],
    }
  );
});

test('first dialog lead line carries statusReason when set', () => {
  const dialog = buildFirstDialog({
    ...normalEnv([ERROR_FULL]),
    statusReason: 'pod failed to start',
  });
  assert.strictEqual(
    dialog.message,
    'Environment "backend" reports 1 error — pod failed to start.'
  );
});

test('first dialog falls back to the env id when no display name is set', () => {
  const dialog = buildFirstDialog({ ...normalEnv([WARNING_BARE]), name: null });
  assert.strictEqual(
    dialog.message,
    'Environment "kubecodertestrepo-a1b2c3" reports 1 warning.'
  );
});

// The ruled bounds (Q15/Q16): the dialog cannot claim which changes will need a
// restart or whether one is needed, cannot state a pending-change count, cannot
// promise a sync fixes anything or is enough — and carries no headless-session
// warning. Asserted as absences so a reworded dialog that drifts into a forbidden
// claim fails even after the exact-string assertions above are updated.
test('first dialog copy makes none of the forbidden claims', () => {
  const dialog = buildFirstDialog({ ...NORMAL_ENV, statusReason: 'pod failed to start' });
  const copy = dialog.message + '\n' + dialog.detail;
  assert.doesNotMatch(copy, /pending/i);
  assert.doesNotMatch(copy, /restart is (required|needed)/i);
  assert.doesNotMatch(copy, /\d+ change/i);
  assert.doesNotMatch(copy, /fix/i);
  assert.doesNotMatch(copy, /enough/i);
  assert.doesNotMatch(copy, /headless/i);
  assert.doesNotMatch(copy, /claude/i);
});

// ---------------------------------------------------------------------------
// Second-dialog copy (CT-12): the refusal is the signal, the reason is the
// controller's prose rendered verbatim, and Cancel is the abort.
// ---------------------------------------------------------------------------

test("second dialog renders the controller's prose reason verbatim", () => {
  assert.deepStrictEqual(
    buildSecondDialog('the service sidecars and the secret mappings changed'),
    {
      message:
        "The sync was refused: pending configuration changes need the environment's pod recreated.",
      detail:
        'The restart is needed because the service sidecars and the secret mappings changed.\n\n' +
        '"Sync Without Restart" applies everything that does not need the restart and leaves the pod running. ' +
        '"Sync & Restart" applies everything and recreates the pod. ' +
        'Cancel makes no change — the refused sync changed nothing.',
      buttons: ['Sync Without Restart', 'Sync & Restart'],
    }
  );
});

test('second dialog with no reason skips the reason line', () => {
  const dialog = buildSecondDialog('');
  assert.strictEqual(
    dialog.detail,
    '"Sync Without Restart" applies everything that does not need the restart and leaves the pod running. ' +
      '"Sync & Restart" applies everything and recreates the pod. ' +
      'Cancel makes no change — the refused sync changed nothing.'
  );
});

// ---------------------------------------------------------------------------
// The flow decisions as a table (CT-11, CT-12, CT-13).
// ---------------------------------------------------------------------------

test('first-dialog button → mode: Sync is safe-sync, Sync & Restart is full-sync', () => {
  assert.strictEqual(modeForFirstChoice('Sync'), 'safe-sync');
  assert.strictEqual(modeForFirstChoice('Sync & Restart'), 'full-sync');
});

test('a dismissed first dialog fires nothing', () => {
  assert.strictEqual(modeForFirstChoice(undefined), null);
  assert.strictEqual(modeForFirstChoice('Cancel'), null);
});

test('second-dialog button → mode: sync is partial-sync, restart is full-sync, abort fires nothing', () => {
  assert.strictEqual(modeForSecondChoice('Sync Without Restart'), 'partial-sync');
  assert.strictEqual(modeForSecondChoice('Sync & Restart'), 'full-sync');
  assert.strictEqual(modeForSecondChoice(undefined), null);
});

const RESTART_REFUSAL = {
  outcome: 'problem',
  status: 409,
  type: 'restart-required',
  problem: {
    type: 'restart-required',
    title: 'environment needs a restart to apply manifest changes',
    restartReason: 'the service sidecars and the environment variables changed',
  },
};
const OTHER_409 = {
  outcome: 'problem',
  status: 409,
  type: 'conflict',
  problem: { type: 'conflict', title: 'environment is not running' },
};
const NON_409_PROBLEM = {
  outcome: 'problem',
  status: 503,
  type: 'secret-catalog-unavailable',
  problem: {
    type: 'secret-catalog-unavailable',
    title: 'secret catalog unavailable',
    detail: 'the catalog Secret is unreadable',
  },
};
const TRANSPORT_FAILURE = { outcome: 'failed', reason: 'timeout after 10000ms' };

const WARNING_STATE = warningPresentation(NORMAL_ENV);

test('a successful sync routes to the re-read, item reverted to warning', () => {
  assert.deepStrictEqual(afterSyncOutcome('safe-sync', { outcome: 'ok', body: {} }, NORMAL_ENV), {
    presentation: WARNING_STATE,
    action: 'reread',
  });
});

test('a safe-sync restart-required refusal opens the second dialog with the reason intact', () => {
  assert.deepStrictEqual(afterSyncOutcome('safe-sync', RESTART_REFUSAL, NORMAL_ENV), {
    presentation: WARNING_STATE,
    action: 'second-dialog',
    restartReason: 'the service sidecars and the environment variables changed',
  });
});

test('a restart-required problem without the restartReason extension yields an empty reason', () => {
  const refusal = {
    outcome: 'problem',
    status: 409,
    type: 'restart-required',
    problem: { type: 'restart-required', title: 'environment needs a restart' },
  };
  assert.strictEqual(afterSyncOutcome('safe-sync', refusal, NORMAL_ENV).restartReason, '');
});

test('a 409 on another slug is a failure, not the second dialog — slug, never status code', () => {
  assert.deepStrictEqual(afterSyncOutcome('safe-sync', OTHER_409, NORMAL_ENV), {
    presentation: WARNING_STATE,
    action: 'report-failure',
    reason: 'environment is not running',
  });
});

test('a non-409 problem is a failure with the operator-facing cause', () => {
  assert.deepStrictEqual(afterSyncOutcome('safe-sync', NON_409_PROBLEM, NORMAL_ENV), {
    presentation: WARNING_STATE,
    action: 'report-failure',
    reason: 'secret catalog unavailable — the catalog Secret is unreadable',
  });
});

test('a transport failure is a failure with its named cause verbatim', () => {
  assert.deepStrictEqual(afterSyncOutcome('safe-sync', TRANSPORT_FAILURE, NORMAL_ENV), {
    presentation: WARNING_STATE,
    action: 'report-failure',
    reason: 'timeout after 10000ms',
  });
});

// No branch can reach a third dialog: the second dialog issues only partial-sync or
// full-sync, and for those modes NO outcome — the restart-required slug included —
// routes back to a dialog. Every terminated branch hands the warning presentation
// back, so none can leave the item spinning.
test('no outcome after a second-dialog mode opens another dialog, and every branch reverts the item', () => {
  for (const mode of ['partial-sync', 'full-sync']) {
    for (const outcome of [
      { outcome: 'ok', body: {} },
      RESTART_REFUSAL,
      OTHER_409,
      NON_409_PROBLEM,
      TRANSPORT_FAILURE,
    ]) {
      const step = afterSyncOutcome(mode, outcome, NORMAL_ENV);
      assert.notStrictEqual(step.action, 'second-dialog');
      assert.deepStrictEqual(step.presentation, WARNING_STATE);
    }
    assert.strictEqual(afterSyncOutcome(mode, RESTART_REFUSAL, NORMAL_ENV).action, 'report-failure');
  }
});

// ---------------------------------------------------------------------------
// failureCause — the named cause a failed call surfaces with (CT-21).
// ---------------------------------------------------------------------------

test('a problem with title and detail names both', () => {
  assert.strictEqual(
    failureCause(NON_409_PROBLEM),
    'secret catalog unavailable — the catalog Secret is unreadable'
  );
});

test('a problem with a title only names the title', () => {
  assert.strictEqual(failureCause(OTHER_409), 'environment is not running');
});

test('a problem decoded without a title falls back to its slug', () => {
  assert.strictEqual(
    failureCause({ outcome: 'problem', status: 409, type: 'conflict', problem: { type: 'conflict' } }),
    'conflict'
  );
});

test('a transport failure names its reason verbatim', () => {
  assert.strictEqual(failureCause(TRANSPORT_FAILURE), 'timeout after 10000ms');
});

// ---------------------------------------------------------------------------
// Recovery mode (slice 151, D205). The surface says the mode in its own voice, off the
// declared field; the controller's entry — one error whose detail carries the refusal —
// is quoted like every other issue, never parsed for the mode and never re-worded.
// ---------------------------------------------------------------------------

const REFUSAL = "manifest failed validation: tools.0.name: 'dev' is reserved";
const RECOVERY_ISSUE = {
  severity: 'error',
  title: 'The environment is in recovery mode',
  detail:
    "KubeCoder refused this environment's configuration, so it is in recovery mode — a minimal " +
    "pod with the repository checkout, and none of the environment's own services, ports or " +
    'tools: ' +
    REFUSAL +
    '. Fix .kubecoder/config.yaml, then sync the environment with a restart (or start it again) ' +
    'to return to normal mode.',
};
const RECOVERY_ISSUE_LINE = 'Error: ' + RECOVERY_ISSUE.title + ' — ' + RECOVERY_ISSUE.detail;

test('a recovery env says recovery mode where a normal one counts its severities', () => {
  assert.deepStrictEqual(warningPresentation(recoveryEnv([RECOVERY_ISSUE])), {
    text: '$(error) KubeCoder: Recovery mode',
    // The whole refusal, verbatim — the fat warning the dev reads without leaving the IDE.
    tooltip: RECOVERY_ISSUE_LINE,
    backgroundColorId: 'statusBarItem.errorBackground',
  });
});

// The keying, both ways round. The second half is not a state the controller produces —
// it is the pin that the word comes off `mode` and off nothing else, so a renderer that
// starts matching issue prose fails here rather than in front of an operator.
test('the recovery word comes off the mode field, never off the issue text', () => {
  assert.strictEqual(
    warningPresentation(recoveryEnv([ERROR_FULL])).text,
    '$(error) KubeCoder: Recovery mode'
  );
  assert.strictEqual(
    warningPresentation(normalEnv([RECOVERY_ISSUE])).text,
    '$(error) KubeCoder: 1 error'
  );
});

test('the first dialog names recovery mode in its lead line and quotes the refusal', () => {
  const dialog = buildFirstDialog(recoveryEnv([RECOVERY_ISSUE]));
  assert.strictEqual(
    dialog.message,
    'Environment "backend" is in recovery mode and reports 1 error.'
  );
  assert.strictEqual(dialog.detail, RECOVERY_ISSUE_LINE + '\n\n' + RESTART_EXPLANATION);
  assert.deepStrictEqual(dialog.buttons, ['Sync', 'Sync & Restart']);
});

test('a normal env is never told it is in recovery', () => {
  assert.strictEqual(
    buildFirstDialog(normalEnv([RECOVERY_ISSUE])).message,
    'Environment "backend" reports 1 error.'
  );
});

// The way out, at this layer: the sync the dev presses ends, and the item goes back to
// saying recovery mode — not to a severity count — whether the fix took or not.
test('a synced recovery env reverts from the spinner to its recovery presentation', () => {
  const env = recoveryEnv([RECOVERY_ISSUE]);
  const step = afterSyncOutcome('full-sync', { outcome: 'ok', body: {} }, env);
  assert.deepStrictEqual(step, { presentation: warningPresentation(env), action: 'reread' });
  assert.strictEqual(step.presentation.text, '$(error) KubeCoder: Recovery mode');
});

// A second bad edit: the controller refuses the full-sync with a 422 before tearing
// anything down, so the dev keeps the floor pod and gets the new refusal in full.
test('a re-refused fix is reported with the controller\'s own title and detail', () => {
  const refused = {
    outcome: 'problem',
    status: 422,
    type: 'validation-error',
    problem: {
      type: 'validation-error',
      title: '.kubecoder/config.yaml is invalid',
      detail: 'manifest failed validation: ports.0.port: input should be a valid integer',
    },
  };
  const step = afterSyncOutcome('full-sync', refused, recoveryEnv([RECOVERY_ISSUE]));
  assert.strictEqual(step.action, 'report-failure');
  assert.strictEqual(
    step.reason,
    '.kubecoder/config.yaml is invalid — manifest failed validation: ports.0.port: input ' +
      'should be a valid integer'
  );
  assert.strictEqual(step.presentation.text, '$(error) KubeCoder: Recovery mode');
});
