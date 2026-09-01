import { test } from 'node:test';
import * as assert from 'node:assert';
import { systemClock } from '../lib/clock';

// The real clock behind the capacity panel's cadence. The suite drives that cadence through a
// clock of its own (test/support/harness.ts), so this is what says the one it substitutes for
// does what the substitute pretends.

function after(delayMs: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, delayMs));
}

// A timer's due time is computed from the event loop's cached time, taken once per iteration and
// so trailing the `Date.now()` this file reads: measured that way a timer lands up to a
// millisecond short of its delay without having dropped it, and a loaded machine is where that
// shows. So the delay below is long enough, and the margin narrow enough, that a delay dropped or
// halved still reads short.
const DELAY_MS = 25;
const MARGIN_MS = 5;

test('now reads the wall clock', () => {
  const before = Date.now();
  const reading = systemClock.now();

  assert.ok(reading >= before, 'the reading is not before the call');
  assert.ok(reading <= Date.now(), 'the reading is not after the call');
});

test('a timer runs once, no sooner than the delay it was given', async () => {
  let runs = 0;
  const started = systemClock.now();
  let ranAt = 0;
  systemClock.after(DELAY_MS, () => {
    runs += 1;
    ranAt = systemClock.now();
  });

  // Scheduled in the same tick as the timer above and due well after it, so the callback has run
  // by the time this resolves however loaded the machine is.
  await after(DELAY_MS + 35);

  assert.strictEqual(runs, 1);
  assert.ok(ranAt - started >= DELAY_MS - MARGIN_MS, 'the callback waited out its delay');
});

test('a cancelled timer never runs', async () => {
  let runs = 0;
  const timer = systemClock.after(5, () => {
    runs += 1;
  });

  timer.cancel();
  await after(40);
  // A second cancel is what a view disposed twice does, and it changes nothing.
  timer.cancel();

  assert.strictEqual(runs, 0);
});
