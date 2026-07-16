'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const { planRestore, planOpen, folderOwns, isHeadless } = require('../lib/plan');

// The fixture carries `mode: 'interactive'` because the worker's list is cross-kind
// and `mode` is REQUIRED on every view — a fixture without it does not model the
// wire shape. The mode-absent fallback is asserted deliberately in its own test
// below, not leant on to keep these green.
function session(overrides) {
  return Object.assign(
    { name: 'claude', state: 'running', mode: 'interactive', cwd: '/work/proj' },
    overrides
  );
}

function headless(overrides) {
  return session(Object.assign({ mode: 'headless' }, overrides));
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
    command: 'exec kc session attach first',
    takeFocus: true,
  });
  assert.strictEqual(panels[1].command, 'exec kc session attach second');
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

// CT-27 — a headless session is never a restore target: it has no tmux to attach,
// so it must produce no panel even though it is running + named + cwd-carrying.
test('drops a headless session, producing no panel', () => {
  const panels = planRestore([headless({ name: 'agent', cwd: '/work/a' })], [], []);
  assert.deepStrictEqual(panels, []);

  // The predicate itself, directly.
  assert.strictEqual(isHeadless({ mode: 'headless' }), true);
  assert.strictEqual(isHeadless({ mode: 'interactive' }), false);
});

// CT-28 — the focus-steal regression. The headless session sorts FIRST by name, so
// without the filter it would take index 0 and grab focus. Assert both that it
// yields no panel and that takeFocus lands on the first INTERACTIVE session.
test('keeps interactive only in a mixed list; focus lands on the first interactive', () => {
  const sessions = [
    headless({ name: 'aaa-headless', cwd: '/work/proj' }),
    session({ name: 'claude', cwd: '/work/proj' }),
    headless({ name: 'bbb-headless', cwd: '/work/proj' }),
    session({ name: 'claude-2', cwd: '/work/proj' }),
  ];
  const panels = planRestore(sessions, [], []);
  assert.deepStrictEqual(panels.map((p) => p.name), ['claude', 'claude-2']);
  // Focus is on the first interactive session, NOT on a dropped headless one.
  assert.strictEqual(panels[0].name, 'claude');
  assert.strictEqual(panels[0].takeFocus, true);
  assert.strictEqual(panels[1].takeFocus, false);
});

// An all-headless list yields zero panels: no error, no focus grab.
test('returns an empty array for an all-headless list', () => {
  const sessions = [
    headless({ name: 'a', cwd: '/work/a' }),
    headless({ name: 'b', cwd: '/work/b' }),
  ];
  assert.deepStrictEqual(planRestore(sessions, [], []), []);
  assert.deepStrictEqual(planRestore(sessions, ['/work/a'], []), []);
});

// Inertness — the ordering-safety claim. Against an interactive-only list (the
// state of the world until the worker's list goes cross-kind) the filter changes
// nothing: the output is exactly what it was before the filter existed. Proven two
// ways — against the explicitly expected panels, and against the same list with
// `mode` stripped entirely (the pre-mode shape).
test('is inert on an interactive-only list: output is unchanged', () => {
  const sessions = [
    session({ name: 'claude', cwd: '/work/proj' }),
    session({ name: 'claude-2', cwd: '/work/proj/sub' }),
  ];
  const panels = planRestore(sessions, ['/work/proj'], []);
  assert.deepStrictEqual(panels, [
    {
      name: 'claude',
      cwd: '/work/proj',
      command: 'exec kc session attach claude',
      takeFocus: true,
    },
    {
      name: 'claude-2',
      cwd: '/work/proj/sub',
      command: 'exec kc session attach claude-2',
      takeFocus: false,
    },
  ]);

  // Identical to the pre-mode shape: adding the filter regressed nothing.
  const withoutMode = sessions.map(({ name, state, cwd }) => ({ name, state, cwd }));
  assert.deepStrictEqual(planRestore(withoutMode, ['/work/proj'], []), panels);
});

// Fail-open: an absent or unrecognised `mode` is KEPT. `mode` is required on the
// wire so neither is a real case, but the fallback must never be "open zero
// panels" — that would silently disable restore wholesale. No throw either.
test('keeps a session whose mode is absent or unrecognised (fail-open)', () => {
  const absent = [{ name: 'no-mode', state: 'running', cwd: '/work/a' }];
  assert.deepStrictEqual(planRestore(absent, [], []).map((p) => p.name), ['no-mode']);

  const unknown = [session({ name: 'weird', cwd: '/work/b', mode: 'future-kind' })];
  assert.deepStrictEqual(planRestore(unknown, [], []).map((p) => p.name), ['weird']);

  // The predicate does not crash on a missing/odd mode.
  assert.strictEqual(isHeadless({}), false);
  assert.strictEqual(isHeadless({ mode: undefined }), false);
  assert.strictEqual(isHeadless({ mode: null }), false);
});

// planOpen — the live SSE open-on-event decision (slice 047).

// TS-01-11 — well-formed signal -> descriptor with the attach command and, per C1,
// takeFocus: false.
test('planOpen returns a no-focus descriptor for a well-formed signal', () => {
  const panel = planOpen({ name: 'claude', cwd: '/work/proj' }, []);
  assert.deepStrictEqual(panel, {
    name: 'claude',
    cwd: '/work/proj',
    command: 'exec kc session attach claude',
    takeFocus: false,
  });
});

// TS-01-12 — missing/empty name or cwd -> null (well-formed check), no throw.
test('planOpen returns null for a malformed signal', () => {
  assert.strictEqual(planOpen({ name: '', cwd: '/work/x' }, []), null);
  assert.strictEqual(planOpen({ name: 'x', cwd: '' }, []), null);
  assert.strictEqual(planOpen({ cwd: '/work/x' }, []), null);
  assert.strictEqual(planOpen({ name: 'x' }, []), null);
  assert.strictEqual(planOpen({ name: undefined, cwd: '/work/x' }, []), null);
  assert.strictEqual(planOpen(null, []), null);
  assert.strictEqual(planOpen(undefined, []), null);
});

// TS-01-13 — name already open -> null (the same name-keyed dedup as restore).
test('planOpen returns null when the name is already an open terminal', () => {
  assert.strictEqual(
    planOpen({ name: 'claude', cwd: '/work/proj' }, ['claude']),
    null
  );
  // A different open name does not block it.
  const panel = planOpen({ name: 'claude', cwd: '/work/proj' }, ['other']);
  assert.strictEqual(panel.name, 'claude');
});

// TS-01-14 — NO folder scoping (C4): planOpen takes only (signal, openNames), so a
// cwd outside any window folder still yields a descriptor — proving the
// folder-scoping step is not applied on this path.
test('planOpen does not apply workspace-folder scoping', () => {
  // A cwd that planRestore would drop as unowned (no folder argument exists here).
  const panel = planOpen({ name: 'cross', cwd: '/elsewhere/outside' }, []);
  assert.deepStrictEqual(panel, {
    name: 'cross',
    cwd: '/elsewhere/outside',
    command: 'exec kc session attach cross',
    takeFocus: false,
  });
});

// TS-01-15 — takeFocus is false even for the first/only signal (no index-0
// exception on the SSE path, unlike restore).
test('planOpen never takes focus, even for the first/only signal', () => {
  const first = planOpen({ name: 'first', cwd: '/work/first' }, []);
  assert.strictEqual(first.takeFocus, false);
});
