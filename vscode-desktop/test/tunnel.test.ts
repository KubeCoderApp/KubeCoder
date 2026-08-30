import { test } from 'node:test';
import * as assert from 'node:assert';
import {
  TUNNEL_SIGN_IN_MESSAGE,
  TUNNEL_STARTING_MESSAGE,
  TUNNEL_WAITING_MESSAGE,
  deviceLogin,
  deviceLoginMessage,
  signInMessage,
  expiresIn,
  startTunnelFlow,
} from '../lib/tunnel';
import type { DeviceLogin, TunnelFlowOptions, TunnelFlowResult } from '../lib/tunnel';
import type { ControllerOutcome } from '../lib/controller';
import type { TunnelStatus } from '../contracts/contracts';

const NOW = Date.parse('2026-08-29T12:00:00Z');

function ok(status: TunnelStatus): ControllerOutcome<TunnelStatus> {
  return { outcome: 'ok', body: status };
}

// What one run of the flow did, beside what it answered: the reads it issued, the lines the
// progress notification showed, the logins it handed over and the gaps it waited out. Every
// answer is scripted, so nothing here touches a clock or a socket.
interface Run {
  result: TunnelFlowResult;
  starts: number;
  polls: number;
  messages: string[];
  logins: DeviceLogin[];
  sleeps: number[];
}

async function run(
  answers: Array<ControllerOutcome<TunnelStatus>>,
  options: Partial<TunnelFlowOptions> & { cancelAfterSleeps?: number } = {}
): Promise<Run> {
  const scripted = [...answers];
  const record: Run = {
    result: { outcome: 'cancelled' },
    starts: 0,
    polls: 0,
    messages: [],
    logins: [],
    sleeps: [],
  };
  let cancelled = false;
  function next(): Promise<ControllerOutcome<TunnelStatus>> {
    const answer = scripted.shift();
    assert.ok(answer !== undefined, 'the flow asked for more answers than the test scripted');
    return Promise.resolve(answer);
  }
  record.result = await startTunnelFlow({
    start: () => {
      record.starts += 1;
      return next();
    },
    poll: () => {
      record.polls += 1;
      return next();
    },
    report: (message) => record.messages.push(message),
    signIn: (login) => record.logins.push(login),
    cancelled: () => cancelled,
    sleep: (delayMs) => {
      record.sleeps.push(delayMs);
      if (options.cancelAfterSleeps !== undefined && record.sleeps.length >= options.cancelAfterSleeps) {
        cancelled = true;
      }
      return Promise.resolve();
    },
    pollIntervalMs: options.pollIntervalMs,
    maxPolls: options.maxPolls,
  });
  return record;
}

// The whole point of the flow: a press against a tunnel that is not up brings it up and then
// opens, where today it would get the open route's bare 404 (R20).
test('a start that answers active is the whole flow', async () => {
  const flow = await run([ok({ state: 'active' })]);

  assert.deepStrictEqual(flow.result, { outcome: 'active' });
  assert.strictEqual(flow.starts, 1);
  assert.strictEqual(flow.polls, 0);
  assert.deepStrictEqual(flow.sleeps, []);
  assert.deepStrictEqual(flow.messages, [TUNNEL_STARTING_MESSAGE]);
});

test('a starting tunnel is polled until it is active', async () => {
  const flow = await run(
    [ok({ state: 'starting' }), ok({ state: 'starting' }), ok({ state: 'active' })],
    { pollIntervalMs: 1500 }
  );

  assert.deepStrictEqual(flow.result, { outcome: 'active' });
  assert.strictEqual(flow.polls, 2);
  assert.deepStrictEqual(flow.sleeps, [1500, 1500]);
  assert.deepStrictEqual(flow.messages, [
    TUNNEL_STARTING_MESSAGE,
    TUNNEL_WAITING_MESSAGE,
    TUNNEL_WAITING_MESSAGE,
  ]);
});

// `inactive` is the worker's settled "the tunnel process is not running" — a spawn that failed or
// a process that exited — so a start that lands back on it did not take and the flow says so
// rather than polling a state that will not move.
test('a tunnel that falls back to inactive fails rather than polling on', async () => {
  const flow = await run([ok({ state: 'starting' }), ok({ state: 'inactive' })]);

  assert.deepStrictEqual(flow.result, {
    outcome: 'failed',
    reason: 'the tunnel did not come up',
  });
  assert.strictEqual(flow.polls, 1);
});

// D042: one login across the whole fleet, ever. The status repeats it on every poll until the
// operator signs in, and a notification per poll would read as an enrolment being asked for over
// and over.
test('the device login is handed over once per code, and again for a new one', async () => {
  const first = {
    state: 'login_required' as const,
    verificationUri: 'https://github.com/login/device',
    userCode: 'ABCD-1234',
  };
  const flow = await run([
    ok(first),
    ok(first),
    ok({ ...first, userCode: 'WXYZ-9876' }),
    ok({ ...first, userCode: 'WXYZ-9876' }),
    ok({ state: 'active' }),
  ]);

  assert.deepStrictEqual(flow.result, { outcome: 'active' });
  assert.deepStrictEqual(
    flow.logins.map((login) => login.userCode),
    ['ABCD-1234', 'WXYZ-9876']
  );
  // The progress line — the copy that outlives the self-dismissing notification — carries the
  // current code and the page on every poll.
  assert.deepStrictEqual(flow.messages, [
    TUNNEL_STARTING_MESSAGE,
    signInMessage(first),
    signInMessage(first),
    signInMessage({ ...first, userCode: 'WXYZ-9876' }),
    signInMessage({ ...first, userCode: 'WXYZ-9876' }),
  ]);
  assert.ok(flow.messages[1].includes('ABCD-1234'), flow.messages[1]);
  assert.ok(flow.messages[1].includes('https://github.com/login/device'), flow.messages[1]);
});

// A `login_required` the worker has not parsed both fields out of yet is nothing the operator can
// act on — a code with no page to enter it at is not a login — so the flow waits for the status
// that carries them instead of raising half a prompt.
test('a login_required carrying no code raises nothing and keeps polling', async () => {
  const flow = await run([
    ok({ state: 'login_required' }),
    ok({ state: 'login_required', userCode: 'ABCD-1234' }),
    ok({ state: 'active' }),
  ]);

  assert.deepStrictEqual(flow.result, { outcome: 'active' });
  assert.deepStrictEqual(flow.logins, []);
  assert.strictEqual(flow.messages.filter((line) => line === TUNNEL_SIGN_IN_MESSAGE).length, 2);
});

// Every refusal the two routes answer — a credential the controller turned down, an environment
// that is not running, a deployment that composes no tunnel, a transport failure — is ONE reason
// for the caller to report. Nothing here reads a status code.
test('a refused start is reported with the controller its own words', async () => {
  const flow = await run([
    {
      outcome: 'problem',
      status: 409,
      type: 'capability-unavailable',
      problem: {
        type: 'capability-unavailable',
        title: 'Capability unavailable',
        status: 409,
      },
    },
  ]);

  assert.deepStrictEqual(flow.result, { outcome: 'failed', reason: 'Capability unavailable' });
  assert.strictEqual(flow.polls, 0);
});

test('a refused poll ends the flow with its own cause', async () => {
  const flow = await run([
    ok({ state: 'starting' }),
    { outcome: 'failed', reason: 'connect ECONNREFUSED' },
  ]);

  assert.deepStrictEqual(flow.result, { outcome: 'failed', reason: 'connect ECONNREFUSED' });
});

// The progress notification is cancellable and the operator can keep working, so a cancel has to
// be read on both sides of the gap: one taken before it costs a poll, one taken during it costs
// the poll it was about to issue.
test('a cancel during the gap ends the flow before the poll it was waiting to make', async () => {
  const flow = await run([ok({ state: 'starting' })], { cancelAfterSleeps: 1 });

  assert.deepStrictEqual(flow.result, { outcome: 'cancelled' });
  assert.strictEqual(flow.polls, 0);
  assert.deepStrictEqual(flow.sleeps, [1000]);
});

test('a flow cancelled before it starts waiting asks nothing further', async () => {
  let cancelled = false;
  const result = await startTunnelFlow({
    start: () => {
      cancelled = true;
      return Promise.resolve(ok({ state: 'starting' }));
    },
    poll: () => assert.fail('a cancelled flow polled'),
    report: () => undefined,
    signIn: () => assert.fail('a cancelled flow raised a login'),
    cancelled: () => cancelled,
    sleep: () => assert.fail('a cancelled flow waited'),
  });

  assert.deepStrictEqual(result, { outcome: 'cancelled' });
});

// The bound on an unattended window. Without it a tunnel stuck `starting` holds a progress
// notification for the life of the window and the press never answers.
test('the wait is given up on after the poll budget', async () => {
  const flow = await run(new Array(5).fill(ok({ state: 'starting' })), { maxPolls: 4 });

  assert.deepStrictEqual(flow.result, {
    outcome: 'failed',
    reason: 'the tunnel was still not up, and the wait was given up on',
  });
  assert.strictEqual(flow.polls, 4);
});

test('a login is read off the status, both fields or nothing', () => {
  assert.deepStrictEqual(
    deviceLogin({
      state: 'login_required',
      verificationUri: 'https://github.com/login/device',
      userCode: 'ABCD-1234',
      expiresAt: '2026-08-29T12:15:00Z',
    }),
    {
      verificationUri: 'https://github.com/login/device',
      userCode: 'ABCD-1234',
      expiresAt: '2026-08-29T12:15:00Z',
    }
  );
  assert.strictEqual(deviceLogin({ state: 'login_required', userCode: 'ABCD-1234' }), undefined);
  assert.strictEqual(
    deviceLogin({ state: 'login_required', verificationUri: 'https://github.com/login/device' }),
    undefined
  );
  assert.strictEqual(
    deviceLogin({
      state: 'login_required',
      verificationUri: 'https://github.com/login/device',
      userCode: '',
    }),
    undefined
  );
});

test('an expiry renders coarsely, and not at all where there is nothing to say', () => {
  assert.strictEqual(expiresIn('2026-08-29T12:15:00Z', NOW), '15 minutes');
  assert.strictEqual(expiresIn('2026-08-29T12:01:30Z', NOW), '1 minute');
  assert.strictEqual(expiresIn('2026-08-29T12:00:30Z', NOW), 'less than a minute');
  assert.strictEqual(expiresIn('2026-08-29T11:59:00Z', NOW), undefined);
  assert.strictEqual(expiresIn('not a timestamp', NOW), undefined);
  assert.strictEqual(expiresIn(undefined, NOW), undefined);
});

// The copy has one job beyond the code and the page: it must not read as an enrolment of the
// environment the operator just pressed, because the login happens once across the whole fleet
// (D042) and a per-environment reading invites one login per environment.
test('the login message carries the code and the page, and speaks for the fleet', () => {
  const message = deviceLoginMessage(
    {
      verificationUri: 'https://github.com/login/device',
      userCode: 'ABCD-1234',
      expiresAt: '2026-08-29T12:15:00Z',
    },
    NOW
  );

  assert.ok(message.includes('ABCD-1234'), message);
  assert.ok(message.includes('https://github.com/login/device'), message);
  assert.ok(message.includes('15 minutes'), message);
  assert.match(message, /whole fleet/);
  assert.match(message, /not for this environment/);
});

// Only the contract's two transient states are waited on: an answer carrying anything else is a
// tunnel that is not up, and polling one is polling something that will never settle — which is a
// progress notification that never answers the press.
test('an answer outside the contract states is not waited on', async () => {
  const flow = await run([ok({ state: 'wedged' } as unknown as TunnelStatus)]);

  assert.deepStrictEqual(flow.result, {
    outcome: 'failed',
    reason: 'the tunnel did not come up',
  });
  assert.deepStrictEqual(flow.sleeps, []);
});

test('a login with no expiry says nothing about one', () => {
  const message = deviceLoginMessage(
    { verificationUri: 'https://github.com/login/device', userCode: 'ABCD-1234' },
    NOW
  );

  assert.ok(!message.includes('expires'), message);
});
