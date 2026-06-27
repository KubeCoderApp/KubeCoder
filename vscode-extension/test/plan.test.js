'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const { planRestore, folderOwns } = require('../lib/plan');

function session(overrides) {
  return Object.assign(
    { name: 'claude', state: 'running', cwd: '/work/proj' },
    overrides
  );
}

// TS-01-01 — running-only filter.
test('keeps only running sessions, drops stopped', () => {
  const sessions = [
    session({ name: 'a', state: 'running', cwd: '/work/a' }),
    session({ name: 'b', state: 'stopped', cwd: '/work/b' }),
    session({ name: 'c', state: 'running', cwd: '/work/c' }),
  ];
  const panels = planRestore(sessions, [], []);
  const names = panels.map((p) => p.name);
  assert.deepStrictEqual(names, ['a', 'c']);
});

// TS-01-02 — malformed-skip (missing/empty name or cwd) without throwing.
test('skips malformed running entries, keeps well-formed siblings', () => {
  const sessions = [
    session({ name: 'ok', cwd: '/work/ok' }),
    session({ name: '', cwd: '/work/x' }),
    session({ name: 'no-cwd', cwd: '' }),
    session({ name: undefined, cwd: '/work/y' }),
    { state: 'running', cwd: '/work/z' }, // no name key at all
    session({ name: 'no-cwd-key', cwd: undefined }),
  ];
  const panels = planRestore(sessions, [], []);
  assert.deepStrictEqual(panels.map((p) => p.name), ['ok']);
});

// TS-01-03 — equal-match.
test('includes a session whose cwd exactly equals an opened folder', () => {
  const sessions = [session({ name: 's', cwd: '/work/proj' })];
  const panels = planRestore(sessions, ['/work/proj'], []);
  assert.strictEqual(panels.length, 1);
  assert.strictEqual(panels[0].name, 's');
});

// TS-01-04 — nested-match, unowned-excluded, prefix-boundary negative.
test('includes nested cwd, excludes unowned and prefix-but-not-boundary', () => {
  const sessions = [
    session({ name: 'nested', cwd: '/work/a/sub' }),
    session({ name: 'unowned', cwd: '/other/place' }),
    session({ name: 'prefix', cwd: '/work/ab' }),
  ];
  const panels = planRestore(sessions, ['/work/a'], []);
  assert.deepStrictEqual(panels.map((p) => p.name), ['nested']);
});

// TS-01-05 — longest-match among overlapping folders; included exactly once.
test('scopes a session to the longest matching folder, opening it once', () => {
  const sessions = [session({ name: 'deep', cwd: '/work/proj/sub' })];
  const panels = planRestore(sessions, ['/work', '/work/proj'], []);
  assert.strictEqual(panels.length, 1);
  assert.strictEqual(panels[0].name, 'deep');
  assert.strictEqual(panels[0].cwd, '/work/proj/sub');
});

// TS-01-06 — no-folders-opens-all; empty-array and undefined behave identically.
test('opens every running session when there are no workspace folders', () => {
  const sessions = [
    session({ name: 'a', cwd: '/anywhere/a' }),
    session({ name: 'b', cwd: '/somewhere/b' }),
  ];
  const withEmpty = planRestore(sessions, [], []);
  const withUndefined = planRestore(sessions, undefined, []);
  assert.deepStrictEqual(withEmpty.map((p) => p.name), ['a', 'b']);
  assert.deepStrictEqual(withUndefined.map((p) => p.name), ['a', 'b']);
});

// TS-01-07 — numeric-aware ordering.
test('orders panels numeric-aware (claude < claude-2 < claude-10)', () => {
  const sessions = [
    session({ name: 'claude-10', cwd: '/work/10' }),
    session({ name: 'claude', cwd: '/work/0' }),
    session({ name: 'claude-2', cwd: '/work/2' }),
  ];
  const panels = planRestore(sessions, [], []);
  assert.deepStrictEqual(
    panels.map((p) => p.name),
    ['claude', 'claude-2', 'claude-10']
  );
});

// TS-01-08 — already-open dedupe.
test('skips a session whose name is already an open terminal', () => {
  const sessions = [
    session({ name: 'open-one', cwd: '/work/a' }),
    session({ name: 'new-one', cwd: '/work/b' }),
  ];
  const panels = planRestore(sessions, [], ['open-one']);
  assert.deepStrictEqual(panels.map((p) => p.name), ['new-one']);
});

// TS-01-09 — focus flag + descriptor shape.
test('flags only index 0 takeFocus and carries the attach command string', () => {
  const sessions = [
    session({ name: 'first', cwd: '/work/first' }),
    session({ name: 'second', cwd: '/work/second' }),
  ];
  const panels = planRestore(sessions, [], []);
  assert.strictEqual(panels.length, 2);
  assert.strictEqual(panels[0].takeFocus, true);
  assert.strictEqual(panels[1].takeFocus, false);
  assert.deepStrictEqual(panels[0], {
    name: 'first',
    cwd: '/work/first',
    command: 'exec worker session attach first',
    takeFocus: true,
  });
  assert.strictEqual(panels[1].command, 'exec worker session attach second');
});

// TS-01-10 — empty result, no throw.
test('returns an empty array when nothing is plannable', () => {
  assert.deepStrictEqual(planRestore([], [], []), []);
  assert.deepStrictEqual(planRestore(undefined, undefined, undefined), []);
  const allStopped = [session({ name: 'a', state: 'stopped', cwd: '/work/a' })];
  assert.deepStrictEqual(planRestore(allStopped, [], []), []);
  const allDeduped = [session({ name: 'a', cwd: '/work/a' })];
  assert.deepStrictEqual(planRestore(allDeduped, [], ['a']), []);
});

// Minor 1 — an empty folder string owns nothing, and an empty folder mixed with
// a real folder still scopes correctly (the real folder decides inclusion).
test('an empty folder owns nothing and does not scope-in every session', () => {
  // Direct unit assertion on the guard.
  assert.strictEqual(folderOwns('', '/work/anything'), false);
  assert.strictEqual(folderOwns('', ''), false);

  // Integration: an empty folder alongside a real folder must not widen scope —
  // only the session under the real folder is opened; an unrelated session is
  // still excluded (it is not owned by the empty folder).
  const sessions = [
    session({ name: 'owned', cwd: '/work/real/sub' }),
    session({ name: 'unrelated', cwd: '/elsewhere/x' }),
  ];
  const panels = planRestore(sessions, ['', '/work/real'], []);
  assert.deepStrictEqual(panels.map((p) => p.name), ['owned']);
});

// Minor 2 — two running sessions sharing a name yield exactly one panel
// (within-list dedupe), folded into the already-open dedupe.
test('collapses two running sessions with the same name into one panel', () => {
  const sessions = [
    session({ name: 'claude', cwd: '/work/a' }),
    session({ name: 'claude', cwd: '/work/b' }),
    session({ name: 'other', cwd: '/work/c' }),
  ];
  const panels = planRestore(sessions, [], []);
  assert.deepStrictEqual(panels.map((p) => p.name), ['claude', 'other']);
  // The first occurrence in numeric-sorted order is kept (cwd '/work/a').
  assert.strictEqual(panels[0].cwd, '/work/a');
});
