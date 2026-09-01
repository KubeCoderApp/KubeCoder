import { test } from 'node:test';
import * as assert from 'node:assert';
import { systemClock } from '../lib/clock';

// The real clock behind the capacity panel's cadence. The suite drives that cadence through a
// clock of its own (test/support/harness.ts), so this is what says the one it substitutes for
// does what the substitute pretends.

function after(delayMs: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, delayMs));
}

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
  systemClock.after(5, () => {
    runs += 1;
    ranAt = systemClock.now();
  });

  await after(40);

  assert.strictEqual(runs, 1);
  assert.ok(ranAt - started >= 5, 'the callback waited out its delay');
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
