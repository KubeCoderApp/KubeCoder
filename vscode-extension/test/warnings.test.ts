import { test } from 'node:test';
import * as assert from 'node:assert';
import type { EnvIssue } from '../contracts/contracts';
import type { ControllerRefusal } from '../lib/controller';
import type { ItemPresentation, PresentedEnvironment } from '../lib/warnings';
import {
  itemPresentation,
  restartingPresentation,
  buildNotification,
  followNotification,
  buildRestartDialog,
  restartConfirmed,
  failureCause,
} from '../lib/warnings';

// Real producer prose, on purpose: the casing is NOT uniform across producers — the
// lifecycle producers write lowercase-initial titles, the read-time producers sentence
// case — and the rendering must quote both verbatim rather than splice or re-case.
const ERROR_FULL: EnvIssue = {
  severity: 'error',
  title: "The environment's pod failed",
  detail: 'exit code 137',
  time: '2026-07-01T12:30:00Z',
};
const WARNING_DETAIL_ONLY: EnvIssue = {
  severity: 'warning',
  title: 'Leftover repository copies',
  detail: 'run Cleanup to remove them',
};
const WARNING_TIME_ONLY: EnvIssue = {
  severity: 'warning',
  title: "the environment's pod went away",
  time: '2026-06-30T08:05:00+00:00',
};
const WARNING_BARE: EnvIssue = { severity: 'warning', title: 'Pod restarted' };

const FOUR_ISSUES = [ERROR_FULL, WARNING_DETAIL_ONLY, WARNING_TIME_ONLY, WARNING_BARE];

// The snapshot the presentation functions read: the issue list, the declared mode and
// the declared setup-running flag, as the wire spells them. Every call site names its
// mode rather than leaning on a default, because the mode is what the surface's own
// words come from.
function normalEnv(issues: EnvIssue[]): PresentedEnvironment {
  return {
    envId: 'kubecodertestrepo-a1b2c3',
    name: 'backend',
    statusReason: null,
    mode: 'normal',
    setupRunning: false,
    issues,
  };
}

function recoveryEnv(issues: EnvIssue[]): PresentedEnvironment {
  return { ...normalEnv(issues), mode: 'recovery' };
}

function settingUpEnv(issues: EnvIssue[]): PresentedEnvironment {
  return { ...normalEnv(issues), setupRunning: true };
}

const NORMAL_ENV = normalEnv(FOUR_ISSUES);

// The item builder answers null for an environment that presents none, which the tests
// below assert as itself. Where a standing presentation's own text is what is read, that
// null is asserted away once, here.
function presented(env: PresentedEnvironment): ItemPresentation {
  const presentation = itemPresentation(env);
  assert.ok(presentation, 'the environment presented no item');
  return presentation;
}

const ERROR_FULL_LINE = "Error: The environment's pod failed — exit code 137 (2026-07-01 12:30 UTC)";
const WARNING_DETAIL_ONLY_LINE = 'Warning: Leftover repository copies — run Cleanup to remove them';
const WARNING_TIME_ONLY_LINE = "Warning: the environment's pod went away (2026-06-30 08:05 UTC)";
const WARNING_BARE_LINE = 'Warning: Pod restarted';

// ---------------------------------------------------------------------------
// The status-bar warning presentation (CT-05, CT-06, CT-15). The tooltip rows cover
// both severities and every combination of the two optional fields, and the mixed
// title casing above proves entries stay verbatim lines — never a spliced sentence.
// ---------------------------------------------------------------------------

test('itemPresentation renders every issue as its own verbatim line', () => {
  assert.deepStrictEqual(itemPresentation(NORMAL_ENV), {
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
  assert.deepStrictEqual(itemPresentation(normalEnv([WARNING_DETAIL_ONLY])), {
    text: '$(warning) KubeCoder: 1 warning',
    tooltip: WARNING_DETAIL_ONLY_LINE,
    backgroundColorId: 'statusBarItem.warningBackground',
  });
});

test('an errors-only list gets the error codicon and background', () => {
  assert.deepStrictEqual(itemPresentation(normalEnv([ERROR_FULL])), {
    text: '$(error) KubeCoder: 1 error',
    tooltip: ERROR_FULL_LINE,
    backgroundColorId: 'statusBarItem.errorBackground',
  });
});

test('an empty list builds no item — on the snapshot and as the retire', () => {
  assert.strictEqual(itemPresentation(normalEnv([])), null);
});

// ---------------------------------------------------------------------------
// The setup-running state (slice 164, R2). It is the one state that stands the item up
// with nothing on the issue list, and the issue list is what outranks it.
// ---------------------------------------------------------------------------

test('a setup-running environment reporting nothing gets the spinner, no background', () => {
  assert.deepStrictEqual(itemPresentation(settingUpEnv([])), {
    text: '$(sync~spin) KubeCoder: setup running',
    tooltip: 'KubeCoder setup in progress',
    backgroundColorId: null,
  });
});

test('setup stopping on an environment reporting nothing takes the item away again', () => {
  assert.strictEqual(itemPresentation(normalEnv([])), null);
});

test('issues outrank a running setup — the spinner never stands in front of them', () => {
  assert.deepStrictEqual(
    itemPresentation(settingUpEnv([ERROR_FULL])),
    itemPresentation(normalEnv([ERROR_FULL]))
  );
});

// CT-18 — an issue a restart did not clear comes back on the post-restart re-read. The
// rebuilt presentation is identical and non-null: the item KEEPS STANDING after an
// accepted restart, and that is a correct state, not a failed one.
test('a re-read returning the same issues after an accepted restart keeps the item standing', () => {
  const before = itemPresentation(NORMAL_ENV);
  const after = itemPresentation(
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

test('restartingPresentation is the built-in spinning sync codicon, in place, no background', () => {
  assert.deepStrictEqual(restartingPresentation(), {
    text: '$(sync~spin) KubeCoder: restarting',
    tooltip: 'KubeCoder restart in progress',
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
    button: 'Restart',
  });
});

test('two issues notify the first with (+1 more)', () => {
  assert.deepStrictEqual(buildNotification([ERROR_FULL, WARNING_BARE]), {
    message: ERROR_FULL_LINE + ' (+1 more)',
    button: 'Restart',
  });
});

test('three issues notify with the operator\'s own "(+2 more)" form', () => {
  assert.deepStrictEqual(buildNotification([WARNING_BARE, ERROR_FULL, WARNING_DETAIL_ONLY]), {
    message: WARNING_BARE_LINE + ' (+2 more)',
    button: 'Restart',
  });
});

test('four issues count (+3 more)', () => {
  const notification = buildNotification(FOUR_ISSUES);
  assert.ok(notification, 'four issues fired no notification');
  assert.strictEqual(notification.message, ERROR_FULL_LINE + ' (+3 more)');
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

const NOTIFICATION = { message: WARNING_BARE_LINE, button: 'Restart' };

// The host's message thenable, as these fixtures stand in for it: a `then` taking the two
// handlers and calling one of them straight away. It answers whatever the handler answered
// rather than another thenable, so it is not a Thenable and is not typed as one — which is
// what the flow is being held to, that it assumes `then` and nothing more. Both handlers
// are declared because Promise.resolve, which is what the flow does with the value, passes
// both.
interface StubThenable {
  then(
    onChoice: (choice: string | undefined) => unknown,
    onError: (reason: unknown) => unknown
  ): unknown;
}

// The one place a stand-in meets the declared parameter: followNotification takes the
// host's own Thenable.
function asThenable(stub: StubThenable): Thenable<string | undefined> {
  return stub as unknown as Thenable<string | undefined>;
}

function resolvingThenable(choice: string | undefined): Thenable<string | undefined> {
  return asThenable({ then: (onChoice) => onChoice(choice) });
}

function rejectingThenable(err: unknown): Thenable<string | undefined> {
  return asThenable({ then: (onChoice, onError) => onError(err) });
}

test('the notification Restart press runs the flow', async () => {
  const calls: unknown[] = [];
  await followNotification(
    resolvingThenable('Restart'),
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
  const calls: unknown[] = [];
  for (const choice of [undefined, 'Not the button']) {
    await followNotification(
      resolvingThenable(choice),
      NOTIFICATION,
      () => {
        calls.push('flow');
      },
      (err) => calls.push(err)
    );
  }
  assert.deepStrictEqual(calls, []);
});

// The await IS the assertion: with no rejection handler this settles as a rejection —
// the unhandled one a detached chain produces in the extension host.
test('a rejecting notification thenable is reported, never left unhandled', async () => {
  const err = new Error('the message host went away');
  const failures: unknown[] = [];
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
// The restart dialog's copy (CT-09, CT-10): the lead line with and without
// statusReason, both severities represented, the issues quoted, the restart explanation
// unconditional — and the negative assertions on the forbidden claims and the headless
// line.
// ---------------------------------------------------------------------------

const RESTART_EXPLANATION =
  'Clearing these warnings needs the environment restarted. ' +
  '"Restart" re-reads the configuration and recreates the environment\'s pod. ' +
  'An invalid configuration is refused with its error and the environment keeps running.';

test('restart dialog lead line without statusReason, issues quoted, restart explanation', () => {
  assert.deepStrictEqual(
    buildRestartDialog(NORMAL_ENV),
    {
      message: 'Environment "backend" reports 1 error and 3 warnings.',
      detail:
        [ERROR_FULL_LINE, WARNING_DETAIL_ONLY_LINE, WARNING_TIME_ONLY_LINE, WARNING_BARE_LINE].join(
          '\n'
        ) +
        '\n\n' +
        RESTART_EXPLANATION,
      buttons: ['Restart'],
    }
  );
});

test('restart dialog lead line carries statusReason when set', () => {
  const dialog = buildRestartDialog({
    ...normalEnv([ERROR_FULL]),
    statusReason: 'pod failed to start',
  });
  assert.strictEqual(
    dialog.message,
    'Environment "backend" reports 1 error — pod failed to start.'
  );
});

test('restart dialog falls back to the env id when no display name is set', () => {
  const dialog = buildRestartDialog({ ...normalEnv([WARNING_BARE]), name: null });
  assert.strictEqual(
    dialog.message,
    'Environment "kubecodertestrepo-a1b2c3" reports 1 warning.'
  );
});

// The ruled bounds (Q15/Q16): the dialog cannot state a pending-change count and cannot
// promise the restart fixes anything or is enough — and it carries no headless-session
// warning. Asserted as absences so a reworded dialog that drifts into a forbidden claim
// fails even after the exact-string assertions above are updated.
test('restart dialog copy makes none of the forbidden claims', () => {
  const dialog = buildRestartDialog({ ...NORMAL_ENV, statusReason: 'pod failed to start' });
  const copy = dialog.message + '\n' + dialog.detail;
  assert.doesNotMatch(copy, /pending/i);
  assert.doesNotMatch(copy, /\d+ change/i);
  assert.doesNotMatch(copy, /fix/i);
  assert.doesNotMatch(copy, /enough/i);
  assert.doesNotMatch(copy, /headless/i);
  assert.doesNotMatch(copy, /claude/i);
});

// ---------------------------------------------------------------------------
// The flow decisions as a table. One dialog, one button: the restart fires on that
// button and on nothing else, and every outcome ends the flow where it is.
// ---------------------------------------------------------------------------

test('only the Restart button restarts; a dismissal fires nothing', () => {
  assert.strictEqual(restartConfirmed('Restart'), true);
  assert.strictEqual(restartConfirmed(undefined), false);
  assert.strictEqual(restartConfirmed('Cancel'), false);
  assert.strictEqual(restartConfirmed('Sync & Restart'), false);
});

const VALIDATION_REFUSAL: ControllerRefusal = {
  outcome: 'problem',
  status: 422,
  type: 'validation-error',
  problem: {
    type: 'validation-error',
    status: 422,
    title: '.kubecoder/config.yaml is invalid',
    detail: "manifest failed validation: tools.0.name: 'dev' is reserved",
  },
};
const NOT_RUNNING_409: ControllerRefusal = {
  outcome: 'problem',
  status: 409,
  type: 'conflict',
  problem: { type: 'conflict', status: 409, title: 'environment is not running' },
};
const ADMISSION_409: ControllerRefusal = {
  outcome: 'problem',
  status: 409,
  type: 'admission-blocked',
  problem: {
    type: 'admission-blocked',
    status: 409,
    title: 'No node can admit the environment',
    detail: 'the node has no room for this environment',
  },
};
const CATALOG_503: ControllerRefusal = {
  outcome: 'problem',
  status: 503,
  type: 'secret-catalog-unavailable',
  problem: {
    type: 'secret-catalog-unavailable',
    status: 503,
    title: 'secret catalog unavailable',
    detail: 'the catalog Secret is unreadable',
  },
};
const TRANSPORT_FAILURE: ControllerRefusal = { outcome: 'failed', reason: 'timeout after 10000ms' };

// The refusal classes the restart route answers with, each named with the controller's
// own words — the 422 is the composition error the dev acts on.
test('every refusal names its operator-facing cause', () => {
  const expected: Array<[ControllerRefusal, string]> = [
    [VALIDATION_REFUSAL, ".kubecoder/config.yaml is invalid — manifest failed validation: tools.0.name: 'dev' is reserved"],
    [NOT_RUNNING_409, 'environment is not running'],
    [ADMISSION_409, 'No node can admit the environment — the node has no room for this environment'],
    [CATALOG_503, 'secret catalog unavailable — the catalog Secret is unreadable'],
    [TRANSPORT_FAILURE, 'timeout after 10000ms'],
  ];
  for (const [outcome, reason] of expected) {
    assert.strictEqual(failureCause(outcome), reason);
  }
});

// ---------------------------------------------------------------------------
// failureCause — the named cause a failed call surfaces with (CT-21).
// ---------------------------------------------------------------------------

test('a problem with title and detail names both', () => {
  assert.strictEqual(
    failureCause(CATALOG_503),
    'secret catalog unavailable — the catalog Secret is unreadable'
  );
});

test('a problem with a title only names the title', () => {
  assert.strictEqual(failureCause(NOT_RUNNING_409), 'environment is not running');
});

test('a problem decoded without a title falls back to its slug', () => {
  // The document as it ARRIVED, not as the contract promises it: `Problem` declares a
  // title, and this pin is what proves the renderer re-reads that field rather than
  // trusting the declaration — a body that reached the client without one names the slug.
  const untitled = {
    outcome: 'problem',
    status: 409,
    type: 'conflict',
    problem: { type: 'conflict' },
  } as unknown as ControllerRefusal;
  assert.strictEqual(failureCause(untitled), 'conflict');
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
const RECOVERY_ISSUE: EnvIssue = {
  severity: 'error',
  title: 'The environment is in recovery mode',
  detail:
    "KubeCoder refused this environment's configuration, so it is in recovery mode — a minimal " +
    "pod with the repository checkout, and none of the environment's own services, ports or " +
    'tools: ' +
    REFUSAL +
    '. Fix .kubecoder/config.yaml, then restart the environment (or stop and start it again) ' +
    'to return to normal mode.',
};
const RECOVERY_ISSUE_LINE = 'Error: ' + RECOVERY_ISSUE.title + ' — ' + RECOVERY_ISSUE.detail;

test('a recovery env says recovery mode where a normal one counts its severities', () => {
  assert.deepStrictEqual(itemPresentation(recoveryEnv([RECOVERY_ISSUE])), {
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
    presented(recoveryEnv([ERROR_FULL])).text,
    '$(error) KubeCoder: Recovery mode'
  );
  assert.strictEqual(
    presented(normalEnv([RECOVERY_ISSUE])).text,
    '$(error) KubeCoder: 1 error'
  );
});

// A recovery env is always mid-something and can be mid-setup too; the mode is what the
// dev needs standing in front of them either way.
test('a recovery environment with setup running still says Recovery mode', () => {
  assert.strictEqual(
    presented({ ...recoveryEnv([RECOVERY_ISSUE]), setupRunning: true }).text,
    '$(error) KubeCoder: Recovery mode'
  );
});

test('the restart dialog names recovery mode in its lead line and quotes the refusal', () => {
  const dialog = buildRestartDialog(recoveryEnv([RECOVERY_ISSUE]));
  assert.strictEqual(
    dialog.message,
    'Environment "backend" is in recovery mode and reports 1 error.'
  );
  assert.strictEqual(dialog.detail, RECOVERY_ISSUE_LINE + '\n\n' + RESTART_EXPLANATION);
  assert.deepStrictEqual(dialog.buttons, ['Restart']);
});

test('a normal env is never told it is in recovery', () => {
  assert.strictEqual(
    buildRestartDialog(normalEnv([RECOVERY_ISSUE])).message,
    'Environment "backend" reports 1 error.'
  );
});

// A second bad edit: the controller refuses the restart with a 422 before tearing
// anything down, so the dev keeps the floor pod and gets the new refusal in full.
test("a re-refused fix is reported with the controller's own title and detail", () => {
  const refused: ControllerRefusal = {
    outcome: 'problem',
    status: 422,
    type: 'validation-error',
    problem: {
      type: 'validation-error',
      status: 422,
      title: '.kubecoder/config.yaml is invalid',
      detail: 'manifest failed validation: ports.0.port: input should be a valid integer',
    },
  };
  assert.strictEqual(
    failureCause(refused),
    '.kubecoder/config.yaml is invalid — manifest failed validation: ports.0.port: input ' +
      'should be a valid integer'
  );
});
