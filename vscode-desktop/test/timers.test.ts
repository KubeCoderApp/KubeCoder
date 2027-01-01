import { test } from 'node:test';
import * as assert from 'node:assert';
import type {
  Timer,
  TimerFailure,
  TimerFailureReason,
  TimerSuccess,
} from '../contracts/contracts';
import { HARD_BREAK } from '../lib/rows';
import {
  TIMER_DELETE_TOKEN,
  TIMER_RUN_TOKEN,
  compareTimers,
  deleteTimerConfirmation,
  latestFailure,
  timerContextValue,
  timerDescription,
  timerIcon,
  timerNext,
  timerReason,
  timerTime,
  timerTooltip,
  timersDayChange,
} from '../lib/timers';
import { TIMER_ROW_CONTEXT } from '../lib/views';

// Every case reads in Amsterdam, which is two hours ahead of UTC in September and one in January —
// so a time rendered in UTC, or in the zone of whatever machine runs the suite, reads differently
// from the one each case expects.
const ZONE = 'Europe/Amsterdam';

// Noon in Amsterdam on 19 September 2026: the `now` every case reads "today" off, unless it names
// its own.
const NOW = Date.parse('2026-09-19T10:00:00Z');

function timer(overrides: Partial<Timer> = {}): Timer {
  return {
    timerId: 't-1',
    repo: 'KubeCoderApp/KubeCoder',
    title: 'Nightly triage',
    prompt: 'Triage the inbox.',
    cron: '0 3 * * *',
    timezone: ZONE,
    createdAt: '2026-09-18T08:00:00Z',
    lastForcedStop: null,
    failedRuns: null,
    retryAt: null,
    inError: false,
    nextRunAt: '2026-09-20T01:00:00Z',
    ...overrides,
  };
}

// A one-off whose `at` occurrence is consumed: no next run until an override gives it a retry.
function oneOff(overrides: Partial<Timer> = {}): Timer {
  return timer({ cron: null, at: '2026-09-19T07:00:00Z', nextRunAt: null, ...overrides });
}

function success(overrides: Partial<TimerSuccess> = {}): TimerSuccess {
  return {
    scheduledFor: '2026-09-19T01:00:00Z',
    startedAt: '2026-09-19T01:00:05Z',
    endedAt: '2026-09-19T01:04:00Z',
    envId: 'env-a',
    sessionName: 'claude-3',
    result: 'Triaged four cards.',
    ...overrides,
  };
}

function failure(overrides: Partial<TimerFailure> = {}): TimerFailure {
  return {
    scheduledFor: '2026-09-18T01:00:00Z',
    startedAt: '2026-09-18T01:00:05Z',
    endedAt: '2026-09-18T01:00:06Z',
    outcome: 'skipped',
    reason: 'in-use',
    ...overrides,
  };
}

// The fleet's labels, as the entry point answers them: an environment it holds by its name, and
// any other by its env-id.
function labelFor(envId: string): string {
  return envId === 'env-a' ? 'KubeCoder-1' : envId;
}

// The ruling: the time alone today, its date on another day, the year only in another year — every
// one of them in the timer's zone, which is what decides which day "today" is, too.
test('a time reads in the timer zone, dated only when it is not today there', () => {
  const cases: Array<{ value: string; now?: number; expected: string; why: string }> = [
    { value: '2026-09-19T01:00:00Z', expected: '03:00', why: 'today, two hours ahead of UTC' },
    { value: '2026-09-20T01:00:00Z', expected: '20 Sep 03:00', why: 'tomorrow' },
    { value: '2026-09-17T08:15:00Z', expected: '17 Sep 10:15', why: 'the day before yesterday' },
    {
      value: '2026-09-18T23:30:00Z',
      expected: '01:30',
      why: 'today in Amsterdam while it is still yesterday in UTC',
    },
    {
      value: '2026-09-19T22:00:00Z',
      now: Date.parse('2026-09-19T21:00:00Z'),
      expected: '20 Sep 00:00',
      why: 'midnight reads 00:00, never 24:00',
    },
    { value: '2027-01-05T02:00:00Z', expected: '5 Jan 2027 03:00', why: 'another year, in CET' },
    { value: '2026-09-19T03:00:00+02:00', expected: '03:00', why: 'an offset on the wire' },
  ];
  for (const entry of cases) {
    assert.strictEqual(
      timerTime(entry.value, ZONE, entry.now === undefined ? NOW : entry.now),
      entry.expected,
      entry.why
    );
  }
});

// A zone this host's time-zone data does not carry is the constructor's RangeError — the row reads
// UTC rather than throwing out of the render.
test('a zone this host does not know reads UTC', () => {
  assert.strictEqual(timerTime('2026-09-19T01:00:00Z', 'Mars/Olympus_Mons', NOW), '01:00');
  assert.strictEqual(timerTime('2026-09-19T01:00:00Z', 'UTC', NOW), '01:00');
});

// The day change is the one in the timer's zone — midnight there, or the jump that skips it, on a
// day as long as the clock makes it — and a time the row showed as today's reads dated from that
// instant on. Two zones change day at the sooner of the two.
test('the day changes at midnight in the timer zone', () => {
  const cases: Array<{ zones: string[]; now: number; expected: string; why: string }> = [
    { zones: [ZONE], now: NOW, expected: '2026-09-19T22:00:00Z', why: 'midnight in CEST' },
    {
      zones: [ZONE],
      now: Date.parse('2026-09-19T22:00:00Z'),
      expected: '2026-09-20T22:00:00Z',
      why: 'a day on from midnight itself',
    },
    {
      zones: [ZONE],
      now: Date.parse('2026-03-28T23:30:00Z'),
      expected: '2026-03-29T22:00:00Z',
      why: 'the 23-hour day the clock goes forward on',
    },
    {
      zones: [ZONE],
      now: Date.parse('2026-10-25T10:00:00Z'),
      expected: '2026-10-25T23:00:00Z',
      why: 'the 25-hour day the clock goes back on',
    },
    {
      zones: ['America/Santiago'],
      now: Date.parse('2026-09-05T16:00:00Z'),
      expected: '2026-09-06T04:00:00Z',
      why: 'a jump from 00:00 to 01:00 that skips midnight',
    },
    {
      zones: [ZONE, 'Asia/Tokyo'],
      now: NOW,
      expected: '2026-09-19T15:00:00Z',
      why: 'the sooner of two zones',
    },
    {
      zones: ['Mars/Olympus_Mons'],
      now: NOW,
      expected: '2026-09-20T00:00:00Z',
      why: 'a zone this host does not know changes day in UTC',
    },
  ];
  for (const entry of cases) {
    const timers = entry.zones.map((zone, index) =>
      timer({ timerId: 't-' + index, timezone: zone })
    );
    const change = timersDayChange(timers, entry.now);
    assert.strictEqual(change, Date.parse(entry.expected), entry.why);
    const shown = new Date(entry.now).toISOString();
    for (const zone of entry.zones) {
      assert.doesNotMatch(timerTime(shown, zone, change - 1), / /, entry.why + ': undated before');
    }
    assert.ok(
      entry.zones.some((zone) => / /.test(timerTime(shown, zone, change))),
      entry.why + ': dated from the change'
    );
  }
  assert.strictEqual(timersDayChange([], NOW), undefined, 'no timers, no day change');
});

test('a value that is no instant is rendered verbatim', () => {
  assert.strictEqual(timerTime('soon', ZONE, NOW), 'soon');
});

// The description beside the title: the project, and when it next runs. A one-off whose occurrence
// is consumed has no next run.
test('the description is the repo and the next run', () => {
  assert.strictEqual(timerDescription(timer(), NOW), 'KubeCoderApp/KubeCoder · 20 Sep 03:00');
  assert.strictEqual(
    timerDescription(timer({ nextRunAt: '2026-09-19T20:00:00Z' }), NOW),
    'KubeCoderApp/KubeCoder · 22:00'
  );
  assert.strictEqual(timerNext(timer({ nextRunAt: null }), NOW), 'no next run');
  assert.strictEqual(
    timerDescription(timer({ nextRunAt: undefined }), NOW),
    'KubeCoderApp/KubeCoder · no next run'
  );
});

// Slice 255 (V09): a one-off's pending retry is its next run, read by its number and its due time
// in the timer's zone — on the row and on the hover's `Next run:` line. A retry already started is
// no next run, and a cron timer never reads as a retry.
test('a pending retry reads as its number and when it is due', () => {
  const pending = oneOff({
    failedRuns: 2,
    retryAt: '2026-09-19T09:20:00Z',
    nextRunAt: '2026-09-19T09:20:00Z',
    lastFailure: failure({ startedAt: '2026-09-19T08:10:00Z', outcome: 'failed', reason: 'timeout' }),
  });
  assert.strictEqual(timerNext(pending, NOW), 'retry 2 at 11:20');
  assert.strictEqual(timerDescription(pending, NOW), 'KubeCoderApp/KubeCoder · retry 2 at 11:20');
  assert.ok(
    timerTooltip(pending, labelFor, NOW)
      .split(HARD_BREAK)
      .includes('Next run: retry 2 at 11:20')
  );

  // Due on another day, the retry is dated as every other time is.
  const tomorrow = oneOff({
    failedRuns: 1,
    retryAt: '2026-09-19T22:30:00Z',
    nextRunAt: '2026-09-19T22:30:00Z',
  });
  assert.strictEqual(timerNext(tomorrow, NOW), 'retry 1 at 20 Sep 00:30');

  // Overdue behind a run now in flight, it is still the next run.
  const overdue = oneOff({
    failedRuns: 1,
    retryAt: '2026-09-19T09:00:00Z',
    nextRunAt: '2026-09-19T09:00:00Z',
    running: {
      scheduledFor: '2026-09-19T08:50:00Z',
      startedAt: '2026-09-19T08:50:00Z',
      startedEnvironment: false,
    },
  });
  assert.strictEqual(timerDescription(overdue, NOW), 'KubeCoderApp/KubeCoder · retry 1 at 11:00');

  // The retry's own run in flight: the count stays, nothing is pending, and no retry is named.
  const inFlight = oneOff({
    failedRuns: 2,
    running: {
      scheduledFor: '2026-09-19T09:20:00Z',
      startedAt: '2026-09-19T09:20:01Z',
      startedEnvironment: false,
    },
  });
  assert.strictEqual(timerDescription(inFlight, NOW), 'KubeCoderApp/KubeCoder · no next run');

  assert.strictEqual(timerNext(timer({ lastFailure: failure() }), NOW), '20 Sep 03:00');
});

// Slice 255 (V09): the error state reads `in error` where the next run does, and the hover says
// so on a line of its own, after the next run and before the records — while the last failure
// stays the ordinary line it is on any timer.
test('a one-off in the error state says so on the row and in the hover', () => {
  const inError = oneOff({
    failedRuns: 4,
    inError: true,
    lastFailure: failure({
      scheduledFor: '2026-09-19T09:20:00Z',
      startedAt: '2026-09-19T09:20:01Z',
      endedAt: '2026-09-19T09:25:00Z',
      outcome: 'failed',
      reason: 'timeout',
      envId: 'env-a',
    }),
  });

  assert.strictEqual(timerDescription(inError, NOW), 'KubeCoderApp/KubeCoder · in error');
  assert.strictEqual(
    timerTooltip(inError, labelFor, NOW),
    [
      '**Nightly triage** · KubeCoderApp/KubeCoder',
      'Schedule: at 09:00',
      'Next run: no next run',
      'In error. Its retries are used up: it runs again only on Run Now.',
      'Last success: never',
      'Last failure: 11:20 — failed: timed out in KubeCoder\\-1',
    ].join(HARD_BREAK)
  );

  // The same last failure outside the error state — a failed run now of a one-off, a cron timer's
  // — carries neither mark.
  const ordinary = oneOff({ lastFailure: inError.lastFailure });
  assert.strictEqual(timerDescription(ordinary, NOW), 'KubeCoderApp/KubeCoder · no next run');
  assert.doesNotMatch(timerTooltip(ordinary, labelFor, NOW), /In error/);
  assert.doesNotMatch(timerTooltip(timer({ lastFailure: failure() }), labelFor, NOW), /In error/);
});

// A run now of a one-off in the error state: while it waits for a slot the row says until when, as
// any queued run does, and the hover keeps the error line above it.
test('a run now in the error state reads as the run it is, the hover still saying in error', () => {
  const queued = oneOff({
    failedRuns: 4,
    inError: true,
    running: {
      scheduledFor: '2026-09-19T09:50:00Z',
      startedAt: '2026-09-19T09:50:00Z',
      startedEnvironment: false,
      queuedUntil: '2026-09-19T10:20:00Z',
    },
  });
  const line = 'Queued until 12:20 — waiting for an environment slot';

  assert.strictEqual(timerDescription(queued, NOW), 'KubeCoderApp/KubeCoder · ' + line);
  const lines = timerTooltip(queued, labelFor, NOW).split(HARD_BREAK);
  assert.deepStrictEqual(lines.slice(2, 5), [
    'Next run: no next run',
    'In error. Its retries are used up: it runs again only on Run Now.',
    line,
  ]);

  const started = oneOff({
    failedRuns: 4,
    inError: true,
    running: { ...(queued.running as NonNullable<Timer['running']>), queuedUntil: null },
  });
  assert.strictEqual(timerDescription(started, NOW), 'KubeCoderApp/KubeCoder · in error');
});

// The more recent of the two records, compared as instants — a failure written with an offset
// that is later than a success written in UTC is later, whatever the strings compare as.
test('the failure is the latest record only when it started after the success', () => {
  assert.strictEqual(latestFailure(timer()), undefined);
  assert.strictEqual(latestFailure(timer({ lastSuccess: success() })), undefined);

  const newer = failure({ startedAt: '2026-09-19T01:00:06Z' });
  assert.strictEqual(latestFailure(timer({ lastSuccess: success(), lastFailure: newer })), newer);

  const alone = failure();
  assert.strictEqual(latestFailure(timer({ lastFailure: alone })), alone);

  const older = failure();
  assert.strictEqual(latestFailure(timer({ lastSuccess: success(), lastFailure: older })), undefined);

  // 03:30 at +02:00 is 01:30Z — later than the success's 01:00:05Z, though it sorts first as text.
  const offset = failure({ startedAt: '2026-09-19T03:30:00+02:00' });
  assert.strictEqual(
    latestFailure(timer({ lastSuccess: success(), lastFailure: offset })),
    offset
  );
});

// The row's icon: a run in flight spins whatever the records say; then the error state wears an
// icon of its own, whatever the last failure's outcome (slice 255, V09); otherwise the more recent
// record decides, and a success or a timer never run reads as the clock.
test('the icon follows the run in flight, then the error state, then the more recent record', () => {
  const running = {
    scheduledFor: '2026-09-19T01:00:00Z',
    startedAt: '2026-09-19T01:00:05Z',
    envId: 'env-a',
    startedEnvironment: false,
  };
  const cases: Array<{ name: string; timer: Timer; icon: string; color: string }> = [
    { name: 'never run', timer: timer(), icon: 'clock', color: 'icon.foreground' },
    {
      name: 'last run succeeded',
      timer: timer({ lastSuccess: success(), lastFailure: failure({ outcome: 'failed' }) }),
      icon: 'clock',
      color: 'icon.foreground',
    },
    {
      name: 'last run skipped',
      timer: timer({ lastFailure: failure() }),
      icon: 'warning',
      color: 'charts.yellow',
    },
    {
      name: 'last run failed',
      timer: timer({
        lastSuccess: success(),
        lastFailure: failure({
          startedAt: '2026-09-19T02:00:00Z',
          outcome: 'failed',
          reason: 'timeout',
        }),
      }),
      icon: 'error',
      color: 'charts.red',
    },
    {
      name: 'running, over a failure',
      timer: timer({ running, lastFailure: failure({ outcome: 'failed' }) }),
      icon: 'sync~spin',
      color: 'charts.blue',
    },
    {
      name: 'in error, the last run failed',
      timer: oneOff({
        failedRuns: 4,
        inError: true,
        lastFailure: failure({ outcome: 'failed', reason: 'timeout' }),
      }),
      icon: 'circle-slash',
      color: 'charts.red',
    },
    {
      name: 'in error, the last run skipped',
      timer: oneOff({ failedRuns: 4, inError: true, lastFailure: failure() }),
      icon: 'circle-slash',
      color: 'charts.red',
    },
    {
      name: 'a run now in flight in the error state',
      timer: oneOff({ failedRuns: 4, inError: true, running, lastFailure: failure() }),
      icon: 'sync~spin',
      color: 'charts.blue',
    },
    {
      name: 'a retry pending after a skip',
      timer: oneOff({
        failedRuns: 1,
        retryAt: '2026-09-19T11:00:00Z',
        nextRunAt: '2026-09-19T11:00:00Z',
        lastFailure: failure(),
      }),
      icon: 'warning',
      color: 'charts.yellow',
    },
    {
      name: 'a retry pending after a failure',
      timer: oneOff({
        failedRuns: 3,
        retryAt: '2026-09-19T11:00:00Z',
        nextRunAt: '2026-09-19T11:00:00Z',
        lastFailure: failure({ outcome: 'failed', reason: 'turn-error' }),
      }),
      icon: 'error',
      color: 'charts.red',
    },
  ];
  for (const entry of cases) {
    assert.deepStrictEqual(
      timerIcon(entry.timer),
      { icon: entry.icon, color: entry.color },
      entry.name
    );
  }
});

// Run now is absent while a run is in flight — the controller refuses it with a `409` — and Delete
// is on every row.
test('a row offers Run now unless a run is in flight, and Delete always', () => {
  assert.strictEqual(
    timerContextValue(timer()),
    [TIMER_ROW_CONTEXT, TIMER_RUN_TOKEN, TIMER_DELETE_TOKEN].join(' ')
  );
  assert.strictEqual(
    timerContextValue(
      timer({
        running: {
          scheduledFor: '2026-09-19T01:00:00Z',
          startedAt: '2026-09-19T01:00:05Z',
          startedEnvironment: true,
        },
      })
    ),
    [TIMER_ROW_CONTEXT, TIMER_DELETE_TOKEN].join(' ')
  );
  // Slice 255 (V04): a retry pending and the error state take neither verb off the row.
  for (const held of [
    oneOff({ failedRuns: 1, retryAt: '2026-09-19T11:00:00Z', nextRunAt: '2026-09-19T11:00:00Z' }),
    oneOff({ failedRuns: 4, inError: true }),
  ]) {
    assert.strictEqual(
      timerContextValue(held),
      [TIMER_ROW_CONTEXT, TIMER_RUN_TOKEN, TIMER_DELETE_TOKEN].join(' ')
    );
  }
});

// The bot's words for all nine reasons (bot/src/kubecoder_bot/render.py, the D2 ruling): a skip
// names no environment, a failure names the one the run reached where the record carries one, and
// a timeout states no duration.
test('every reason has its words, with the environment and without it', () => {
  const cases: Array<{ reason: TimerFailureReason; reached: string; unreached: string }> = [
    {
      reason: 'in-use',
      reached: 'every environment was in use',
      unreached: 'every environment was in use',
    },
    {
      reason: 'no-environment',
      reached: 'the project has no environment a run may take',
      unreached: 'the project has no environment a run may take',
    },
    {
      reason: 'no-capacity',
      reached: 'no capacity to start an environment',
      unreached: 'no capacity to start an environment',
    },
    {
      reason: 'start',
      reached: 'could not start KubeCoder\\-1',
      unreached: 'could not start an environment',
    },
    {
      reason: 'worker-unreachable',
      reached: 'could not reach the worker in KubeCoder\\-1',
      unreached: 'could not reach the worker',
    },
    { reason: 'timeout', reached: 'timed out in KubeCoder\\-1', unreached: 'timed out' },
    {
      reason: 'turn-error',
      reached: 'the turn ended in an error in KubeCoder\\-1',
      unreached: 'the turn ended in an error',
    },
    {
      reason: 'controller-restarted',
      reached: 'lost to a controller restart in KubeCoder\\-1',
      unreached: 'lost to a controller restart',
    },
    {
      reason: 'controller-error',
      reached: 'the controller hit an unexpected error in KubeCoder\\-1',
      unreached: 'the controller hit an unexpected error',
    },
  ];
  for (const entry of cases) {
    assert.strictEqual(
      timerReason(failure({ reason: entry.reason, envId: 'env-a' }), labelFor),
      entry.reached,
      entry.reason + ' with an environment'
    );
    assert.strictEqual(
      timerReason(failure({ reason: entry.reason, envId: null }), labelFor),
      entry.unreached,
      entry.reason + ' without one'
    );
  }
});

// This extension updates itself on its own clock, so it can meet a controller whose reason set has
// grown past its own: that reason reads as its slug rather than breaking the hover.
test('a reason newer than this build reads as its slug', () => {
  const newer = failure({ reason: 'quota_exhausted' as TimerFailureReason, envId: 'env-a' });
  assert.strictEqual(timerReason(newer, labelFor), 'quota\\_exhausted');
});

// The hover, whole: the schedule, the next run, the run in flight, then the two records kept apart
// — the failure with its outcome, its words and every environment it judged. No zone is named.
test('the hover carries the schedule, the run in flight and both records apart', () => {
  const hover = timerTooltip(
    timer({
      running: {
        scheduledFor: '2026-09-19T09:55:00Z',
        startedAt: '2026-09-19T09:55:02Z',
        envId: 'env-a',
        sessionName: 'claude-4',
        startedEnvironment: false,
      },
      lastSuccess: success(),
      lastFailure: failure({
        judged: [
          { envId: 'env-a', detail: 'session claude-2 is working' },
          { envId: 'env-b', detail: 'its setup is still running' },
        ],
      }),
    }),
    labelFor,
    NOW
  );

  assert.strictEqual(
    hover,
    [
      '**Nightly triage** · KubeCoderApp/KubeCoder',
      'Schedule: cron `0 3 * * *`',
      'Next run: 20 Sep 03:00',
      'Running since 11:55 in KubeCoder\\-1',
      'Last success: 03:00 in KubeCoder\\-1',
      'Last failure: 18 Sep 03:00 — skipped: every environment was in use:',
      '• KubeCoder\\-1: session claude\\-2 is working',
      '• env\\-b: its setup is still running',
    ].join(HARD_BREAK)
  );
  assert.doesNotMatch(hover, /Amsterdam|Europe|UTC/);
});

// Slice 240 (ruling D2): a run waiting for an environment slot reads "Queued until …" in the
// timer's zone, on the row in place of the next run and in the hover in place of "Running since".
test('a run waiting for a slot reads queued until when, on the row and in the hover', () => {
  const queued = timer({
    running: {
      scheduledFor: '2026-09-19T01:00:00Z',
      startedAt: '2026-09-19T01:00:05Z',
      startedEnvironment: false,
      queuedUntil: '2026-09-19T01:30:05Z',
    },
  });
  const line = 'Queued until 03:30 — waiting for an environment slot';

  assert.strictEqual(timerDescription(queued, NOW), 'KubeCoderApp/KubeCoder · ' + line);
  assert.strictEqual(
    timerTooltip(queued, labelFor, NOW),
    [
      '**Nightly triage** · KubeCoderApp/KubeCoder',
      'Schedule: cron `0 3 * * *`',
      'Next run: 20 Sep 03:00',
      line,
      'Last success: never',
      'Last failure: never',
    ].join(HARD_BREAK)
  );
  assert.strictEqual(timerIcon(queued).icon, 'sync~spin');
  assert.ok(!timerContextValue(queued).includes(TIMER_RUN_TOKEN));

  // Once the run has its environment the field is cleared and the run reads as running.
  const started = timer({
    running: { ...(queued.running as NonNullable<Timer['running']>), queuedUntil: null },
  });
  assert.strictEqual(timerDescription(started, NOW), 'KubeCoderApp/KubeCoder · 20 Sep 03:00');
  assert.match(timerTooltip(started, labelFor, NOW), /Running since 03:00/);
});

// A timer never run says so of both records, and a one-off states its instant — in the zone, dated
// by the same rule as every other time.
test('a one-off never run says so of both records', () => {
  const hover = timerTooltip(
    timer({ cron: null, at: '2026-09-25T07:00:00Z', nextRunAt: '2026-09-25T07:00:00Z' }),
    labelFor,
    NOW
  );

  assert.strictEqual(
    hover,
    [
      '**Nightly triage** · KubeCoderApp/KubeCoder',
      'Schedule: at 25 Sep 09:00',
      'Next run: 25 Sep 09:00',
      'Last success: never',
      'Last failure: never',
    ].join(HARD_BREAK)
  );
});

// A failure that reached no environment names none, and one that judged none ends without the
// colon that would lead into the judged lines.
test('a failure that judged nothing ends its line on the reason', () => {
  const hover = timerTooltip(
    timer({
      lastFailure: failure({ outcome: 'failed', reason: 'controller-error', envId: null }),
    }),
    labelFor,
    NOW
  );
  const lines = hover.split(HARD_BREAK);

  assert.strictEqual(
    lines[lines.length - 1],
    'Last failure: 18 Sep 03:00 — failed: the controller hit an unexpected error'
  );
});

// Wire text is prose, not markup: a title, a repo and a judged environment's detail are escaped,
// and a cron carrying a backtick stays inside its code span.
test('wire text in the hover is escaped', () => {
  const hover = timerTooltip(
    timer({
      title: 'Sweep *all* the_things',
      repo: 'KubeCoderApp/Kube_Coder',
      cron: '0 3 * * `1`',
      lastFailure: failure({
        judged: [{ envId: 'env-a', detail: 'Admission blocked [node](x)' }],
      }),
    }),
    labelFor,
    NOW
  );

  assert.ok(hover.startsWith('**Sweep \\*all\\* the\\_things** · KubeCoderApp/Kube\\_Coder'), hover);
  assert.ok(hover.includes('Schedule: cron `` 0 3 * * `1` ``'), hover);
  assert.ok(hover.includes('• KubeCoder\\-1: Admission blocked \\[node\\]\\(x\\)'), hover);
});

test('timers order by title, then repo, then id', () => {
  const rows = [
    timer({ timerId: 't-3', title: 'b' }),
    timer({ timerId: 't-2', title: 'a', repo: 'z/z' }),
    timer({ timerId: 't-1', title: 'a', repo: 'z/z' }),
    timer({ timerId: 't-4', title: 'a', repo: 'a/a' }),
  ];

  assert.deepStrictEqual(
    rows.sort(compareTimers).map((row) => row.timerId),
    ['t-4', 't-1', 't-2', 't-3']
  );
});

// Delete's modal names the timer by its title and its project, and its affirmative is the verb.
test('the delete confirmation names the timer and its project', () => {
  assert.deepStrictEqual(deleteTimerConfirmation(timer()), {
    message: 'Delete timer Nightly triage · KubeCoderApp/KubeCoder?',
    detail: "It runs no more, and it can't be restored.",
    affirmative: 'Delete',
  });
});
