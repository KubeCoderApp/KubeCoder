import { test } from 'node:test';
import * as assert from 'node:assert';
import {
  ENROLLMENT_ASKING_MESSAGE,
  ENROLLMENT_NO_CREDENTIAL_REASON,
  ENROLLMENT_TIMEOUT_REASON,
  ENROLLMENT_UNREADABLE_STATE_REASON,
  enrollmentPrompt,
  runEnrollment,
  suggestedClientName,
} from '../lib/enrollment';
import type { EnrollmentFlowOptions, EnrollmentResult } from '../lib/enrollment';
import type { ControllerOutcome } from '../lib/controller';
import type { ClientEnrollmentStatus, ClientEnrollmentTicket } from '../contracts/contracts';

const TICKET: ClientEnrollmentTicket = {
  requestId: 'Zm9vYmFyYmF6cXV4MTIzNDU2',
  verificationCode: '418306',
  name: 'macbook',
};

const CREDENTIAL = 'fixture-client-credential';

function ok(status: ClientEnrollmentStatus): ControllerOutcome<ClientEnrollmentStatus> {
  return { outcome: 'ok', body: status };
}

function pending(): ControllerOutcome<ClientEnrollmentStatus> {
  return ok({ state: 'pending', name: TICKET.name, credential: null });
}

// What one run did, beside what it answered: the request ids it polled by, the lines the progress
// notification showed and the gaps it waited out. Every answer is scripted, so nothing here
// touches a clock or a socket.
interface Run {
  result: EnrollmentResult;
  parks: number;
  polledBy: string[];
  messages: string[];
  sleeps: number[];
}

async function run(
  answers: Array<ControllerOutcome<ClientEnrollmentStatus>>,
  options: Partial<EnrollmentFlowOptions> & {
    parked?: ControllerOutcome<ClientEnrollmentTicket>;
    cancelBefore?: boolean;
    cancelAfterSleeps?: number;
  } = {}
): Promise<Run> {
  const scripted = [...answers];
  const record: Run = {
    result: { outcome: 'cancelled' },
    parks: 0,
    polledBy: [],
    messages: [],
    sleeps: [],
  };
  let cancelled = options.cancelBefore === true;

  record.result = await runEnrollment({
    park: () => {
      record.parks += 1;
      return Promise.resolve(
        options.parked === undefined ? { outcome: 'ok', body: TICKET } : options.parked
      );
    },
    poll: (requestId) => {
      record.polledBy.push(requestId);
      const answer = scripted.shift();
      assert.ok(answer !== undefined, 'the flow asked for more answers than the test scripted');
      return Promise.resolve(answer);
    },
    report: (message) => record.messages.push(message),
    cancelled: () => cancelled,
    sleep: (delayMs) => {
      record.sleeps.push(delayMs);
      if (
        options.cancelAfterSleeps !== undefined &&
        record.sleeps.length >= options.cancelAfterSleeps
      ) {
        cancelled = true;
      }
      return Promise.resolve();
    },
    pollIntervalMs: options.pollIntervalMs,
    maxPolls: options.maxPolls,
  });
  return record;
}

// The controller normalises a name to trimmed lowercase and refuses anything outside
// `[a-z0-9][a-z0-9._-]*` at 40 characters, so the seed is shaped to fit rather than handed over
// as a hostname and refused. It is only a seed: the operator edits the box freely.
test('a hostname is shaped into a name the controller accepts', () => {
  assert.strictEqual(suggestedClientName('DESKTOP-PVG'), 'desktop-pvg');
  assert.strictEqual(suggestedClientName('  laptop.home  '), 'laptop.home');
  assert.strictEqual(suggestedClientName('pieter’s ThinkPad'), 'pieter-s-thinkpad');
  assert.strictEqual(suggestedClientName('--kubecoder'), 'kubecoder');
  assert.strictEqual(suggestedClientName('x'.repeat(64)), 'x'.repeat(40));
});

// A hostname that shapes to nothing seeds nothing: the box opens empty rather than pre-filled
// with a name the controller would refuse.
test('a hostname with nothing usable in it seeds nothing', () => {
  assert.strictEqual(suggestedClientName('---'), undefined);
  assert.strictEqual(suggestedClientName(''), undefined);
  assert.strictEqual(suggestedClientName(undefined), undefined);
});

// The code is the whole of what the operator compares against the Telegram prompt, and the name
// is the controller's normalised spelling rather than what was typed.
test('the waiting line carries the code and the name the request was parked under', () => {
  const prompt = enrollmentPrompt(TICKET);

  assert.ok(prompt.includes('418306'), prompt);
  assert.ok(prompt.includes('macbook'), prompt);
});

// The whole point of the flow: the machine ends up holding the credential the operator approved,
// without anything being pasted.
test('an approval hands back the credential and the name it was minted for', async () => {
  const flow = await run([ok({ state: 'approved', name: TICKET.name, credential: CREDENTIAL })]);

  assert.deepStrictEqual(flow.result, {
    outcome: 'approved',
    credential: CREDENTIAL,
    name: 'macbook',
  });
  assert.strictEqual(flow.parks, 1);
  // The first poll is issued at once: an operator who answers while the notification is still
  // drawing is collected on the spot, and the approval's window is what is left of the TTL.
  assert.deepStrictEqual(flow.sleeps, []);
  assert.deepStrictEqual(flow.messages, [ENROLLMENT_ASKING_MESSAGE, enrollmentPrompt(TICKET)]);
});

// The wait is on a human, and the code stays on screen for the whole of it: the line the
// notification shows is written once and never rewritten to something that drops it.
test('a pending request is polled by its own id until it is answered', async () => {
  const flow = await run(
    [pending(), pending(), ok({ state: 'approved', name: TICKET.name, credential: CREDENTIAL })],
    { pollIntervalMs: 1500 }
  );

  assert.strictEqual(flow.result.outcome, 'approved');
  assert.deepStrictEqual(flow.polledBy, [TICKET.requestId, TICKET.requestId, TICKET.requestId]);
  assert.deepStrictEqual(flow.sleeps, [1500, 1500]);
  assert.deepStrictEqual(flow.messages, [ENROLLMENT_ASKING_MESSAGE, enrollmentPrompt(TICKET)]);
});

// A denial is the one answer that says the operator said no. It carries the name, so what the
// caller reports names the request that was refused.
test('a denial ends the flow as a denial', async () => {
  const flow = await run([pending(), ok({ state: 'denied', name: TICKET.name, credential: null })]);

  assert.deepStrictEqual(flow.result, { outcome: 'denied', name: 'macbook' });
});

// `gone` is expired, already collected, or never held — including an approval that landed in the
// last seconds of the TTL, which the controller does not extend (187's close-out B4). It is start
// over, and it is deliberately not the same outcome as a denial.
test('gone is its own outcome and never a denial', async () => {
  const flow = await run([ok({ state: 'gone', name: null, credential: null })]);

  assert.deepStrictEqual(flow.result, { outcome: 'gone' });
});

// The credential is on that one response and nowhere else, ever: a read that answers `approved`
// burns the request, so there is nothing to poll for and the flow says what happened.
test('an approval carrying no credential is a failure, not something to poll past', async () => {
  for (const credential of [null, undefined, '']) {
    const flow = await run([ok({ state: 'approved', name: TICKET.name, credential })]);

    assert.deepStrictEqual(flow.result, {
      outcome: 'failed',
      reason: ENROLLMENT_NO_CREDENTIAL_REASON,
    });
    assert.deepStrictEqual(flow.sleeps, []);
  }
});

// The four states are the contract's whole set. Anything else is a controller this version cannot
// read, and waiting one out is waiting on nothing.
test('a state outside the contract ends the flow rather than being waited out', async () => {
  const flow = await run([
    ok({ state: 'approving' as ClientEnrollmentStatus['state'], name: null, credential: null }),
  ]);

  assert.deepStrictEqual(flow.result, {
    outcome: 'failed',
    reason: ENROLLMENT_UNREADABLE_STATE_REASON,
  });
});

// Every refusal the park can answer — a name the controller rejects (422), a name a static client
// holds and a parked set that is full (both 409) — is one reason for the caller to report, and
// nothing is polled for a request that was never parked.
test('a refused park is reported and polls nothing', async () => {
  const flow = await run([], {
    parked: {
      outcome: 'problem',
      status: 422,
      type: 'validation-error',
      problem: { type: 'validation-error', title: 'Invalid name', status: 422 },
    },
  });

  assert.deepStrictEqual(flow.result, { outcome: 'failed', reason: 'Invalid name' });
  assert.deepStrictEqual(flow.polledBy, []);
});

// A poll that never reached the controller is a failure rather than a state: nothing answered, so
// there is nothing to read, and a flow that went on polling would hold the notification open over
// a controller that is not there.
test('a poll that fails ends the flow', async () => {
  const flow = await run([pending(), { outcome: 'failed', reason: 'request error: ECONNREFUSED' }]);

  assert.deepStrictEqual(flow.result, {
    outcome: 'failed',
    reason: 'request error: ECONNREFUSED',
  });
});

// The operator's cancel is read before every poll, so a cancelled wait stops issuing them — both
// on the way in and out of the gap between two.
test('a cancelled wait stops polling', async () => {
  const before = await run([], { cancelBefore: true });
  assert.deepStrictEqual(before.result, { outcome: 'cancelled' });
  assert.deepStrictEqual(before.polledBy, []);
  // The request is parked all the same: the cancel lands after the flow asked for it, and there
  // is no route that un-parks one — its TTL is what ends it.
  assert.strictEqual(before.parks, 1);

  const during = await run([pending(), pending()], { cancelAfterSleeps: 1 });
  assert.deepStrictEqual(during.result, { outcome: 'cancelled' });
  assert.strictEqual(during.polledBy.length, 1);
});

// The bound only catches a controller that answers `pending` forever: the request's own 300s TTL
// expires first, so what normally ends an unanswered flow is the controller's `gone`.
test('an unanswerable poll is bounded rather than run forever', async () => {
  const flow = await run([pending(), pending(), pending()], { maxPolls: 2 });

  assert.deepStrictEqual(flow.result, { outcome: 'failed', reason: ENROLLMENT_TIMEOUT_REASON });
  assert.strictEqual(flow.polledBy.length, 3);
});
