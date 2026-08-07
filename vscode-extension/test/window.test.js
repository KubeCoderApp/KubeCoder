'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const { mintWindowId, mintLaunchId, declaredEventsPath } = require('../lib/window');

const EVENTS_PATH = '/local/sessions/events';

// TS-05-01 — a minted id is a non-empty opaque string, and two mints never collide.
// Collision-freedom is the only property the routing rests on: two windows on one
// env pod must not mint the same token, or the filter cannot tell them apart.
test('mintWindowId returns a fresh non-empty token every call', () => {
  const first = mintWindowId();
  const second = mintWindowId();

  assert.strictEqual(typeof first, 'string');
  assert.ok(first.length > 0, 'a minted id must be non-empty');
  assert.notStrictEqual(first, second, 'two mints must not collide');
});

// A launch id identifies ONE panel, not a window (slice 131, R2), so two presses of
// Start Claude Session in the same window must not share one: the frame read trusts a
// minted id as proof of which panel emitted the signal, and a repeat would record one
// session's name against another panel — and suppress that session's restore forever.
test('mintLaunchId returns a fresh non-empty token per press', () => {
  const first = mintLaunchId();
  const second = mintLaunchId();

  assert.strictEqual(typeof first, 'string');
  assert.ok(first.length > 0, 'a minted launch id must be non-empty');
  assert.notStrictEqual(first, second, 'two presses must not share a launch id');
  // The two identities never collide either: a launch id is not a window id, and the
  // frame read tells them apart by the field they arrive in.
  assert.notStrictEqual(mintLaunchId(), mintWindowId());
});

// TS-05-02 — a window WITH an id declares it as the windowId query parameter, which
// is what makes the worker's deliverability read routing-aware (CT-28).
test('declaredEventsPath carries the window id as a query parameter', () => {
  assert.strictEqual(
    declaredEventsPath(EVENTS_PATH, 'w-123'),
    '/local/sessions/events?windowId=w-123'
  );
});

// TS-05-03 — a window with NO id declares nothing: the base path, byte-identical to
// the pre-R1 request. An omitted declaration means "declared none" worker-side,
// which accepts every signal — the fail-open path (CT-28), and the mirror of
// acceptsSignal's own no-minted-id case.
test('declaredEventsPath declares nothing when the window has no id', () => {
  assert.strictEqual(declaredEventsPath(EVENTS_PATH, ''), EVENTS_PATH);
  assert.strictEqual(declaredEventsPath(EVENTS_PATH, undefined), EVENTS_PATH);
  assert.strictEqual(declaredEventsPath(EVENTS_PATH, null), EVENTS_PATH);
  // A non-string id is not a real case (the mint returns a string), but it must
  // degrade to "declared none" rather than being stringified into the URL.
  assert.strictEqual(declaredEventsPath(EVENTS_PATH, 42), EVENTS_PATH);
});

// TS-05-04 — the id is an opaque token the worker never parses, so it is
// percent-encoded rather than assumed URL-safe: a token containing & or = must not
// be able to forge a second query parameter.
test('declaredEventsPath percent-encodes the token', () => {
  assert.strictEqual(
    declaredEventsPath(EVENTS_PATH, 'a&b=c d'),
    '/local/sessions/events?windowId=a%26b%3Dc%20d'
  );
});
