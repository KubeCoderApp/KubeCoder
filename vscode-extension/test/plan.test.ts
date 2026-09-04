import { test } from 'node:test';
import * as assert from 'node:assert';
import type { SessionView } from '../contracts/contracts';
import type { AsReceived, PanelDescriptor } from '../lib/plan';
import {
  planRestore,
  planOpen,
  planAttach,
  folderOwns,
  isHeadless,
  acceptsSignal,
  isOwnLaunch,
} from '../lib/plan';

// The fixtures are typed AS RECEIVED, the shape the guards themselves take: their whole
// job is to hand the planner values the wire cannot promise — a `name` that is absent,
// empty or not a string, a `mode` nobody has heard of — and each of those is an
// assertion about what the module does with them, not an accident of untyped code.
type SessionFixture = AsReceived<SessionView>;

// planOpen answers a descriptor or null, and the null answers below are asserted as
// such. This is where the reads that follow a descriptor say so to the compiler.
function openedPanel(panel: PanelDescriptor | null): PanelDescriptor {
  assert.ok(panel);
  return panel;
}

// The fixture carries `mode: 'interactive'` because the worker's list is cross-kind
// and `mode` is REQUIRED on every view — a fixture without it does not model the
// wire shape. The mode-absent fallback is asserted deliberately in its own test
// below, not leant on to keep these green.
function session(overrides: SessionFixture = {}): SessionFixture {
  return Object.assign(
    { name: 'claude', state: 'running', mode: 'interactive', cwd: '/work/proj' },
    overrides
  );
}

function headless(overrides: SessionFixture = {}): SessionFixture {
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

// TS-01-08 — already-open dedupe. The third argument is the list of session names
// the already-open panels are ATTACHED to (read off their injected env by the
// caller), not their tab titles — see lib/terminal.ts.
test('skips a session already carried by an open panel', () => {
  const sessions = [
    session({ name: 'open-one', cwd: '/work/a' }),
    session({ name: 'new-one', cwd: '/work/b' }),
  ];
  const panels = planRestore(sessions, [], ['open-one']);
  assert.deepStrictEqual(panels.map((p) => p.name), ['new-one']);
});

// CT-19/CT-20 — the dedup keys on the identity list it is GIVEN and on nothing else.
// The caller filters terminals it did not create out of that list, so an open
// terminal that is not one of ours reaches this layer as an absent entry and must
// not suppress a panel. Pinned here because it is the behaviour the re-key had to
// preserve: before it, a retitled panel produced exactly this input (its title no
// longer matching any session) and a second panel opened onto the same tmux session.
test('opens a session absent from the identity list, whatever else is open', () => {
  const sessions = [session({ name: 'claude', cwd: '/work/a' })];

  // Nothing of ours is open (the window holds only foreign terminals, all filtered
  // out upstream) -> the panel opens.
  assert.deepStrictEqual(planRestore(sessions, [], []).map((p) => p.name), ['claude']);

  // A DIFFERENT session of ours is open -> the panel still opens.
  assert.deepStrictEqual(
    planRestore(sessions, [], ['claude-2']).map((p) => p.name),
    ['claude']
  );

  // Its own session is open -> skipped. The identity list is what decides, and a
  // near-miss does not count: the compare is verbatim, as it was on names.
  assert.deepStrictEqual(planRestore(sessions, [], ['claude']), []);
  assert.deepStrictEqual(
    planRestore(sessions, [], ['Claude']).map((p) => p.name),
    ['claude']
  );
});

// CT-20 — the ordering and focus rules still hold when the identity list suppresses
// the session that would otherwise have taken index 0. The surviving first panel
// takes focus; this is the interaction most easily broken by a dedup change.
test('keeps numeric ordering and the index-0 focus rule across a dedup skip', () => {
  const sessions = [
    session({ name: 'claude-10', cwd: '/work/10' }),
    session({ name: 'claude', cwd: '/work/0' }),
    session({ name: 'claude-2', cwd: '/work/2' }),
  ];
  const panels = planRestore(sessions, [], ['claude']);
  assert.deepStrictEqual(panels.map((p) => p.name), ['claude-2', 'claude-10']);
  assert.strictEqual(panels[0].takeFocus, true);
  assert.strictEqual(panels[1].takeFocus, false);
});

// TS-01-09 — focus flag + descriptor shape.
test('flags only index 0 takeFocus and carries the attach executable + argv', () => {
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
    shellPath: 'kc',
    shellArgs: ['session', 'attach', 'first'],
    takeFocus: true,
  });
  assert.deepStrictEqual(panels[1].shellArgs, ['session', 'attach', 'second']);
});

// CT-22 — the attach is an executable + argument vector, never a command string for
// a shell to interpret. The session name is its OWN argv element, verbatim, for every
// name shape the worker allocates (the numeric suffixes are the ones a naive split on
// spaces would still get right, so they are asserted as elements rather than as text).
// Each descriptor also gets its own array, so a later mutation of one panel's argv
// cannot reach another's.
test('carries the session name as its own argv element, never a command string', () => {
  const sessions = [
    session({ name: 'claude', cwd: '/work/proj' }),
    session({ name: 'claude-2', cwd: '/work/proj' }),
    session({ name: 'claude-10', cwd: '/work/proj' }),
  ];
  const panels = planRestore(sessions, [], []);
  assert.deepStrictEqual(
    panels.map((p) => p.shellArgs),
    [
      ['session', 'attach', 'claude'],
      ['session', 'attach', 'claude-2'],
      ['session', 'attach', 'claude-10'],
    ]
  );
  for (const panel of panels) {
    assert.strictEqual(panel.shellPath, 'kc');
    // No command-string field survives on either path — nothing is handed to a shell.
    assert.strictEqual('command' in panel, false);
    assert.strictEqual(panel.shellArgs[2], panel.name);
  }
  assert.notStrictEqual(panels[0].shellArgs, panels[1].shellArgs);

  const opened = openedPanel(planOpen({ name: 'claude-10', cwd: '/work/proj' }, []));
  assert.deepStrictEqual(opened.shellArgs, ['session', 'attach', 'claude-10']);
  assert.strictEqual('command' in opened, false);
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
      shellPath: 'kc',
      shellArgs: ['session', 'attach', 'claude'],
      takeFocus: true,
    },
    {
      name: 'claude-2',
      cwd: '/work/proj/sub',
      shellPath: 'kc',
      shellArgs: ['session', 'attach', 'claude-2'],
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
    shellPath: 'kc',
    shellArgs: ['session', 'attach', 'claude'],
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

// TS-01-13 — session already carried by an open panel -> null (the same identity
// dedup as restore, from the same source: the panels' injected env, not their tabs).
test('planOpen returns null when the session is already carried by an open panel', () => {
  assert.strictEqual(
    planOpen({ name: 'claude', cwd: '/work/proj' }, ['claude']),
    null
  );
  // A different open session does not block it.
  const panel = openedPanel(planOpen({ name: 'claude', cwd: '/work/proj' }, ['other']));
  assert.strictEqual(panel.name, 'claude');
  // Nor does an empty list — the state a window is in when every open terminal is
  // one the extension did not create and the caller filtered them all out.
  assert.strictEqual(openedPanel(planOpen({ name: 'claude', cwd: '/work/proj' }, [])).name, 'claude');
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
    shellPath: 'kc',
    shellArgs: ['session', 'attach', 'cross'],
    takeFocus: false,
  });
});

// TS-01-15 — takeFocus is false even for the first/only signal (no index-0
// exception on the SSE path, unlike restore).
test('planOpen never takes focus, even for the first/only signal', () => {
  const first = openedPanel(planOpen({ name: 'first', cwd: '/work/first' }, []));
  assert.strictEqual(first.takeFocus, false);
});

// planOpen window-id routing (slice 071, R1) — the worker fans every open-session
// signal out to EVERY connected window, so this predicate is what makes a session
// started from one window's terminal open its panel only there.

// TS-01-16 — the acceptance predicate itself, as a table. It is the one statement
// of the rule on this side and the worker's opensession.Accepts is its twin; the
// two must agree or `kc` reports a panel that never opens.
test('acceptsSignal implements the match-or-empty predicate', () => {
  // Signal carries no window id -> every window opens it (the bot / plain
  // pod-shell path, unchanged from before R1).
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w' }, 'win-a'), true);
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w', windowId: '' }, 'win-a'), true);

  // This window has no minted id -> it opens everything (fail-open).
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w', windowId: 'win-b' }, ''), true);
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w', windowId: 'win-b' }, undefined), true);

  // Both empty -> open.
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w' }, ''), true);

  // Equal ids -> open. Differing -> skip.
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w', windowId: 'win-a' }, 'win-a'), true);
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w', windowId: 'win-b' }, 'win-a'), false);

  // Verbatim compare — the id is an opaque token, never case-folded or trimmed.
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w', windowId: 'WIN-A' }, 'win-a'), false);
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w', windowId: ' win-a' }, 'win-a'), false);

  // A non-string id on either side reads as absent (open), never as a coerced
  // string that would match nothing and drop the panel in every window.
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w', windowId: 42 }, 'win-a'), true);
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w', windowId: null }, 'win-a'), true);
  assert.strictEqual(acceptsSignal({ name: 'a', cwd: '/w', windowId: 'win-b' }, 42), true);
  assert.strictEqual(acceptsSignal(null, 'win-a'), true);
});

// TS-01-17 — a signal with no window id opens in this window even though it has a
// minted id. This is the bot / non-VS-Code path and must not regress.
test('planOpen opens a signal that carries no window id', () => {
  const panel = openedPanel(planOpen({ name: 'from-bot', cwd: '/work/b' }, [], 'win-a'));
  assert.strictEqual(panel.name, 'from-bot');

  const empty = openedPanel(
    planOpen({ name: 'empty-id', cwd: '/work/b', windowId: '' }, [], 'win-a')
  );
  assert.strictEqual(empty.name, 'empty-id');
});

// TS-01-18 — a signal addressed to THIS window opens; one addressed to another
// window is skipped. This is R1's whole point.
test('planOpen opens a matching window id and skips a differing one', () => {
  const mine = planOpen({ name: 'mine', cwd: '/work/m', windowId: 'win-a' }, [], 'win-a');
  assert.deepStrictEqual(mine, {
    name: 'mine',
    cwd: '/work/m',
    shellPath: 'kc',
    shellArgs: ['session', 'attach', 'mine'],
    takeFocus: false,
  });

  const theirs = planOpen({ name: 'theirs', cwd: '/work/t', windowId: 'win-b' }, [], 'win-a');
  assert.strictEqual(theirs, null);
});

// TS-01-19 — a window with NO minted id opens everything, whatever the signal says.
// Fail-open: a window whose mint/injection failed opening too much is the pre-R1
// behaviour, while one opening nothing is a silent total regression of restore.
test('planOpen opens every signal when this window has no minted id', () => {
  const panel = openedPanel(planOpen({ name: 'any', cwd: '/work/a', windowId: 'win-b' }, [], ''));
  assert.strictEqual(panel.name, 'any');

  const undef = openedPanel(planOpen({ name: 'any', cwd: '/work/a', windowId: 'win-b' }, []));
  assert.strictEqual(undef.name, 'any');
});

// TS-01-20 — the window-id check COMPOSES with the existing checks rather than
// replacing them: well-formedness still rejects, and the name dedup still applies
// to a signal this window accepts.
test('planOpen composes the window-id check with well-formedness and dedup', () => {
  // Malformed AND addressed here -> still null (well-formedness first).
  assert.strictEqual(
    planOpen({ name: '', cwd: '/work/x', windowId: 'win-a' }, [], 'win-a'),
    null
  );
  assert.strictEqual(
    planOpen({ name: 'x', cwd: '', windowId: 'win-a' }, [], 'win-a'),
    null
  );

  // Addressed here but already open -> still null (dedup survives).
  assert.strictEqual(
    planOpen({ name: 'claude', cwd: '/work/p', windowId: 'win-a' }, ['claude'], 'win-a'),
    null
  );

  // Addressed elsewhere but NOT open -> null for the routing reason alone.
  assert.strictEqual(
    planOpen({ name: 'claude', cwd: '/work/p', windowId: 'win-b' }, [], 'win-a'),
    null
  );

  // Addressed here, not open, well-formed -> the descriptor.
  const panel = openedPanel(
    planOpen({ name: 'claude', cwd: '/work/p', windowId: 'win-a' }, ['other'], 'win-a')
  );
  assert.strictEqual(panel.name, 'claude');
});

// TS-01-21 — C1 and C4 are unchanged by the routing: a matching signal whose cwd is
// outside every window folder still opens, and still never takes focus.
test('planOpen keeps no-focus and no-folder-scoping under window-id routing', () => {
  const panel = planOpen(
    { name: 'cross', cwd: '/elsewhere/outside', windowId: 'win-a' },
    [],
    'win-a'
  );
  assert.deepStrictEqual(panel, {
    name: 'cross',
    cwd: '/elsewhere/outside',
    shellPath: 'kc',
    shellArgs: ['session', 'attach', 'cross'],
    takeFocus: false,
  });
});

// isOwnLaunch — the launch-id read (slice 131, R2). A frame carrying an id this
// window minted is the Start Claude Session panel naming the session its picker
// landed on, not a session to open.

test('isOwnLaunch recognises a frame from a panel this window launched', () => {
  const signal = { name: 'claude', cwd: '/work/p', launchId: 'launch-1' };
  assert.strictEqual(isOwnLaunch(signal, ['launch-1']), true);
  assert.strictEqual(isOwnLaunch(signal, ['launch-0', 'launch-1']), true);
});

// The ids are read off the panels that are still OPEN, so a frame naming a closed
// one is not recognised and takes the ordinary path — which is what stops a
// recording outliving its panel and suppressing that session's restore forever.
test('isOwnLaunch rejects a launch id this window did not mint or no longer holds', () => {
  const signal = { name: 'claude', cwd: '/work/p', launchId: 'launch-1' };
  assert.strictEqual(isOwnLaunch(signal, []), false);
  assert.strictEqual(isOwnLaunch(signal, ['launch-2']), false);
  assert.strictEqual(isOwnLaunch(signal, undefined), false);
  // Verbatim compare, like the window id's: an opaque token is not normalised.
  assert.strictEqual(isOwnLaunch(signal, ['LAUNCH-1']), false);
  assert.strictEqual(isOwnLaunch(signal, [' launch-1']), false);
});

// Every frame the worker emitted before this channel existed carries no launch id,
// and an empty one must never match an empty entry: both mean "no panel of mine".
test('isOwnLaunch rejects a frame carrying no usable launch id', () => {
  assert.strictEqual(isOwnLaunch({ name: 'claude', cwd: '/work/p' }, ['launch-1']), false);
  assert.strictEqual(isOwnLaunch({ name: 'claude', cwd: '/work/p', launchId: '' }, ['']), false);
  assert.strictEqual(isOwnLaunch({ name: 'claude', cwd: '/work/p', launchId: 42 }, [42]), false);
  assert.strictEqual(isOwnLaunch(null, ['launch-1']), false);
});

// Well-formedness still gates: a frame with no name has nothing to record, and
// recording '' would put an identity on the panel that matches no session at all.
test('isOwnLaunch rejects a malformed frame whatever id it carries', () => {
  assert.strictEqual(isOwnLaunch({ name: '', cwd: '/work/p', launchId: 'launch-1' }, ['launch-1']), false);
  assert.strictEqual(isOwnLaunch({ name: 'claude', cwd: '', launchId: 'launch-1' }, ['launch-1']), false);
});

// NOT composed with the window-id routing: the window that minted the id is the one
// that recognises it, whatever window the frame is addressed to. A window whose own
// window-id mint failed injects none, so its launch's frame carries no window id —
// and it must still recognise its own panel.
test('isOwnLaunch ignores the window id the frame carries', () => {
  const base = { name: 'claude', cwd: '/work/p', launchId: 'launch-1' };
  assert.strictEqual(isOwnLaunch({ ...base, windowId: 'win-b' }, ['launch-1']), true);
  assert.strictEqual(isOwnLaunch(base, ['launch-1']), true);
  // And planOpen still decides that same frame the way it decides every other, so a
  // window holding no such id opens a panel on it exactly as it does today.
  assert.strictEqual(openedPanel(planOpen({ ...base, windowId: 'win-a' }, [], 'win-a')).name, 'claude');
});

// planAttach — the desktop extension's attach (slice 181, R26/R27). It resolves a NAME
// against the worker's own list and answers the panel that attaches it, or null.

// The cwd on the descriptor is the SESSION's, off the list — never one the caller could
// have supplied, because the caller supplies nothing but a name.
test('planAttach attaches the named session in the folder the list records', () => {
  const panel = openedPanel(
    planAttach('claude-2', [session(), session({ name: 'claude-2', cwd: '/work/other' })])
  );
  assert.deepStrictEqual(panel, {
    name: 'claude-2',
    cwd: '/work/other',
    shellPath: 'kc',
    shellArgs: ['session', 'attach', 'claude-2'],
    takeFocus: true,
  });
});

// A folder outside every workspace folder is attached exactly as one inside is: there is no
// scoping on this path, for planOpen's C4 reason — the operator picked this session.
test('planAttach applies no workspace-folder scoping', () => {
  assert.strictEqual(openedPanel(planAttach('claude', [session({ cwd: '/elsewhere' })])).cwd, '/elsewhere');
});

// The three the restore filters on, one at a time: a headless session has no tmux to
// attach, a stopped one has nothing running, and a malformed entry names no folder.
test('planAttach refuses a session that cannot be attached', () => {
  assert.strictEqual(planAttach('claude', [headless()]), null);
  assert.strictEqual(planAttach('claude', [session({ state: 'exited' })]), null);
  assert.strictEqual(planAttach('claude', [session({ cwd: '' })]), null);
  assert.strictEqual(planAttach('claude', [session({ name: '' })]), null);
});

// A name the list does not carry is nothing to attach — the session ended between the row
// being drawn and the button being pressed, which is exactly the race the read here exists
// to lose safely.
test('planAttach refuses a name the list does not carry', () => {
  assert.strictEqual(planAttach('claude-9', [session()]), null);
  assert.strictEqual(planAttach('claude', []), null);
  assert.strictEqual(planAttach('claude', undefined), null);
  assert.strictEqual(planAttach('claude', null), null);
});

// The argument crosses a command boundary, so it is whatever the caller passed: a name that
// is not a usable string attaches nothing rather than reaching `kc` as one.
test('planAttach refuses an unusable name', () => {
  assert.strictEqual(planAttach('', [session({ name: '' })]), null);
  assert.strictEqual(planAttach(undefined, [session()]), null);
  assert.strictEqual(planAttach(42, [session()]), null);
  assert.strictEqual(planAttach({ name: 'claude' }, [session()]), null);
});

// The dedup is deliberately NOT here: the caller answers a session that already has a panel
// with that panel and reveals it, before any create is considered, and openPanel's own live
// re-read is the guard behind that (docs/panel-lifecycle.md). The descriptor is what that
// branch reads the name off, so refusing one here would cost the reveal, not a create.
test('planAttach does not dedupe against open panels', () => {
  assert.strictEqual(openedPanel(planAttach('claude', [session()])).name, 'claude');
});
