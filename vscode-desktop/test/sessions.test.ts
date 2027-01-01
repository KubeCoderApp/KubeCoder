import { test } from 'node:test';
import * as assert from 'node:assert';
import type { SessionView } from '../contracts/contracts';
import {
  SESSION_ATTACH_TOKEN,
  SESSION_ROW_SCHEME,
  SESSION_STOP_TOKEN,
  displayCwd,
  launchFolderPicks,
  relativeAge,
  sessionContextValue,
  sessionIcon,
  sessionRowId,
  sessionRowResourceUri,
  sessionRows,
  sessionTooltip,
  stopSessionConfirmation,
} from '../lib/sessions';
import type { SessionRow } from '../lib/sessions';
import { SESSION_ROW_CONTEXT } from '../lib/views';
import { ENV_ROW_SCHEME } from '../lib/env-row';

function session(overrides?: Partial<SessionView>): SessionView {
  return {
    name: 'claude',
    title: 'Reviewing the deploy chart',
    state: 'running',
    mode: 'interactive',
    cwd: '/work/DesignAssistant',
    lastActivityAt: '2026-06-16T18:40:11Z',
    working: false,
    ...overrides,
  };
}

// The row that session becomes under an environment. Built through the tree's own constructor, so
// no test asserts against a row shape the tree never builds.
function row(overrides?: Partial<SessionView>, lingering = false): SessionRow {
  return sessionRows('env-a', [session(overrides)], lingering)[0];
}

// D087, the fleet-wide display rule: a cwd under `/work/` shows the segment after it and
// everything else shows verbatim. The trailing slash on the prefix is what keeps `/workshop` out.
test('a cwd renders in the TUI display form', () => {
  assert.strictEqual(displayCwd('/work/DesignAssistant'), 'DesignAssistant');
  assert.strictEqual(displayCwd('/work/a/b'), 'a/b');
  assert.strictEqual(displayCwd('/work'), '/work');
  assert.strictEqual(displayCwd('/work/'), '/work/');
  assert.strictEqual(displayCwd('/workshop'), '/workshop');
  assert.strictEqual(displayCwd('/home/me'), '/home/me');
  assert.strictEqual(displayCwd('/tmp/x'), '/tmp/x');
});

// The coarse single-unit age the bot renders on a session's detail, and the same wording.
test('a last-activity stamp renders as a coarse single-unit age', () => {
  const now = Date.parse('2026-06-16T18:40:11Z');
  const ago = (seconds: number): string =>
    relativeAge(new Date(now - seconds * 1000).toISOString(), now);

  assert.strictEqual(ago(0), 'just now');
  assert.strictEqual(ago(59), 'just now');
  assert.strictEqual(ago(60), '1 minute');
  assert.strictEqual(ago(120), '2 minutes');
  assert.strictEqual(ago(3600), '1 hour');
  assert.strictEqual(ago(3600 * 5), '5 hours');
  assert.strictEqual(ago(86400), '1 day');
  assert.strictEqual(ago(86400 * 3), '3 days');
  // A stamp ahead of this machine's clock is not a negative age.
  assert.strictEqual(ago(-600), 'just now');
});

// A value the runtime cannot read as a date renders as itself: the panel still draws.
test('an unreadable last-activity stamp renders verbatim', () => {
  assert.strictEqual(relativeAge('whenever', Date.now()), 'whenever');
});

// R24: the sparkle the in-pod extension gives a session's terminal panel. A stopped session keeps
// the icon and loses the colour, as a stopped environment row does.
test('a session row carries the sparkle, tinted by its state', () => {
  assert.deepStrictEqual(sessionIcon(row()), { icon: 'sparkle', color: 'charts.green' });
  assert.deepStrictEqual(sessionIcon(row({ state: 'stopped' })), {
    icon: 'sparkle',
    color: 'disabledForeground',
  });
});

// A lingering row's `state` is the last thing the worker said before the environment left
// `running`: it names nothing that is running now, so the row takes the stopped tint whatever that
// state reads.
test('a lingering row is tinted stopped whatever its state says', () => {
  assert.deepStrictEqual(sessionIcon(row({}, true)), {
    icon: 'sparkle',
    color: 'disabledForeground',
  });
});

// The order within a kind is the worker's own: neither surface states another, so nothing is
// re-sorted inside the interactive half.
test('the sessions are the rows, in the order the worker listed them', () => {
  const rows = sessionRows(
    'env-a',
    [
      session({ name: 'claude-2', title: 'Porting the title algorithm' }),
      session({ name: 'claude' }),
    ],
    false
  );

  assert.deepStrictEqual(
    rows.map((entry) => entry.session.name),
    ['claude-2', 'claude']
  );
  assert.deepStrictEqual(
    rows.map((entry) => entry.kind),
    ['session', 'session']
  );
});

// R3: the headless ones go to the bottom as a block, wherever the worker listed them, and each
// half keeps that listing order inside itself.
test('the headless rows follow the interactive ones as a block', () => {
  const rows = sessionRows(
    'env-a',
    [
      session({ name: 'h-1', mode: 'headless' }),
      session({ name: 'i-1' }),
      session({ name: 'h-2', mode: 'headless' }),
      session({ name: 'i-2' }),
    ],
    false
  );

  assert.deepStrictEqual(
    rows.map((entry) => entry.session.name),
    ['i-1', 'i-2', 'h-1', 'h-2']
  );
});

// The rows of an environment that is not running are its last known set, and every one of them is
// lingering — the flag is the environment's status and nothing about the session.
test('every row under a non-running environment lingers', () => {
  const rows = sessionRows('env-a', [session(), session({ name: 'h-1', mode: 'headless' })], true);

  assert.deepStrictEqual(
    rows.map((entry) => entry.lingering),
    [true, true]
  );
  assert.deepStrictEqual(
    sessionRows('env-a', [session()], false).map((entry) => entry.lingering),
    [false]
  );
});

// R4: an environment with no sessions has no children at all — no notice row stands in for the
// empty set, because the expander the tree then leaves off is what says there are none.
test('an environment with no sessions has no rows', () => {
  assert.deepStrictEqual(sessionRows('env-a', [], false), []);
});

// A child's id shares the tree's id space with the environment rows, whose ids are bare env-ids.
// Env-ids are DNS-label-safe, so the separator is what keeps the two apart.
test('a child row id cannot collide with an environment row id', () => {
  const envId = 'kubecoderapp-kubecoder-90d8b7';
  const rows = sessionRows(envId, [session()], false);

  assert.strictEqual(sessionRowId(envId, 'claude'), envId + '::claude');
  assert.strictEqual(rows[0].envId, envId);
  // The separator is what puts every child id out of the id space the environment rows use, and
  // an env-id carries none of its own.
  assert.ok(!envId.includes(':'));
  assert.ok(sessionRowId(envId, 'claude').startsWith(envId + '::'));
});

// The hover says what the row's label and its folder do not: which slot, what state, which kind,
// the absolute path and how long ago it moved.
test('the hover carries the session beyond its label', () => {
  const now = Date.parse('2026-06-16T18:45:11Z');
  const value = sessionTooltip(row({ name: 'claude-2', mode: 'headless' }), now);

  assert.ok(value.startsWith('**Reviewing the deploy chart**'), value);
  assert.ok(value.includes('`claude-2` · Running · Headless'), value);
  assert.ok(value.includes('`/work/DesignAssistant`'), value);
  assert.ok(value.includes('Last activity: 5 minutes'), value);
});

// A lingering row's icon is already stopped whatever its state says (above), and the hover may
// not contradict it. The state word stays — it is the last thing the worker said, and worth
// knowing — but qualified, so the line reads as history rather than as a claim about now.
test('a lingering row qualifies the state in its hover as last known', () => {
  const now = Date.parse('2026-06-16T18:45:11Z');

  const lingering = sessionTooltip(row({ state: 'running' }, true), now);
  assert.ok(lingering.includes('`claude` · Running (last known) · Interactive'), lingering);

  const live = sessionTooltip(row({ state: 'running' }), now);
  assert.ok(live.includes('`claude` · Running · Interactive'), live);
  assert.ok(!live.includes('last known'), live);
});

// The title is free text lifted out of a Claude transcript: it is prose, not markup, and an
// underscore in it must not turn the rest of the hover into emphasis.
test('a title carrying markdown is escaped into the hover', () => {
  const value = sessionTooltip(row({ title: 'fix _the_ *thing*' }), Date.now());

  assert.ok(value.includes('**fix \\_the\\_ \\*thing\\***'), value);
});

// P5's rule, inherited: no hover this extension builds out of wire text may be flagged
// `supportThemeIcons`, so nothing the hover writes itself may look like a glyph either — and a
// `$(…)` off the wire has to reach the operator as text. A title escapes into the hover; a cwd
// sits in a code span, where markdown has no escape at all, so what keeps that one text is the
// absent flag (asserted over the wiring in test/extension.test.ts).
test('the hover writes no theme-icon sequence of its own', () => {
  assert.ok(!sessionTooltip(row(), Date.now()).includes('$('));

  const value = sessionTooltip(row({ title: 'run $(date)', cwd: '/work/$(date)' }), Date.now());
  assert.ok(value.includes('run $\\(date\\)'), value);
  assert.ok(value.includes('`/work/$(date)`'), value);
});

// --- the row's own verbs (R24/R26) -----------------------------------------------------------

// The kind marker leads, so an environment's buttons cannot reach a session row and a session's
// cannot reach an environment one.
test('a session row leads with its kind', () => {
  assert.ok(sessionContextValue(row(), true).startsWith(SESSION_ROW_CONTEXT + ' '));
  assert.ok(sessionContextValue(row(), false).startsWith(SESSION_ROW_CONTEXT + ' '));
});

// Stop is ungated: the route removes the session and its slot whatever its liveness, so it is what
// clears a stopped row too — the bot offers it on every session's detail for the same reason.
test('the stop token is on every live session row', () => {
  for (const entry of [
    row(),
    row({ state: 'stopped' }),
    row({ mode: 'headless' }),
    row({ mode: 'headless', state: 'stopped' }),
  ]) {
    for (const attached of [true, false]) {
      assert.ok(
        sessionContextValue(entry, attached).split(' ').includes(SESSION_STOP_TOKEN),
        JSON.stringify(entry.session) + ' offers no stop'
      );
    }
  }
});

// A lingering row carries the kind marker and nothing else: every button a session row can draw is
// gated on one of the two tokens, so dropping both is what leaves it with none. The gate is the
// ENVIRONMENT's status — a running environment whose worker has gone keeps its verbs, and a call
// that does not go through is reported instead.
test('a lingering row carries the kind marker and no verb at all', () => {
  for (const entry of [
    row({}, true),
    row({ state: 'stopped' }, true),
    row({ mode: 'headless' }, true),
  ]) {
    for (const attached of [true, false]) {
      assert.strictEqual(sessionContextValue(entry, attached), SESSION_ROW_CONTEXT);
    }
  }
});

// R26: the arrow is a tmux attach, so it needs all three — this window attached to that
// environment, an `interactive` session (the list is unified across both kinds and a headless one
// has no tmux at all), and a session that is running.
test('the attach token needs the window, the kind and the liveness', () => {
  const cases: Array<{ row: SessionRow; attached: boolean; offered: boolean }> = [
    { row: row(), attached: true, offered: true },
    { row: row(), attached: false, offered: false },
    { row: row({ mode: 'headless' }), attached: true, offered: false },
    { row: row({ state: 'stopped' }), attached: true, offered: false },
    { row: row({ mode: 'headless', state: 'stopped' }), attached: true, offered: false },
  ];
  for (const entry of cases) {
    assert.strictEqual(
      sessionContextValue(entry.row, entry.attached).split(' ').includes(SESSION_ATTACH_TOKEN),
      entry.offered,
      JSON.stringify(entry.row.session) + ' attached=' + entry.attached
    );
  }
});

// --- the muted rows (R3, and the lingering set) ------------------------------------------------

// The muting hangs off a synthetic `resourceUri`, which is the one mechanism that colours a row's
// LABEL. A row carries it IFF it is muted: the decoration behind the scheme never moves, so a row
// that stops being muted has to lose the URI rather than keep one the host has already cached a
// colour for.
test('a headless row and a lingering row are addressed for muting; a live one is not', () => {
  assert.strictEqual(sessionRowResourceUri(row()), undefined);
  assert.strictEqual(sessionRowResourceUri(row({ state: 'stopped' })), undefined);

  assert.strictEqual(
    sessionRowResourceUri(row({ mode: 'headless' })),
    SESSION_ROW_SCHEME + ':/env-a::claude'
  );
  assert.strictEqual(
    sessionRowResourceUri(row({}, true)),
    SESSION_ROW_SCHEME + ':/env-a::claude'
  );
  assert.strictEqual(
    sessionRowResourceUri(row({ mode: 'headless' }, true)),
    SESSION_ROW_SCHEME + ':/env-a::claude'
  );
});

// The URI addresses the row it is on, so two rows are two resources — the host decorates per URI,
// and a scheme shared with the environment rows' would put the attached marker on a session.
test('a muted row is addressed by its own row id, under its own scheme', () => {
  const rows = sessionRows(
    'env-a',
    [session({ name: 'h-1', mode: 'headless' }), session({ name: 'h-2', mode: 'headless' })],
    false
  );

  assert.deepStrictEqual(rows.map((entry) => sessionRowResourceUri(entry)), [
    SESSION_ROW_SCHEME + ':/' + sessionRowId('env-a', 'h-1'),
    SESSION_ROW_SCHEME + ':/' + sessionRowId('env-a', 'h-2'),
  ]);
  assert.notStrictEqual(SESSION_ROW_SCHEME, ENV_ROW_SCHEME);
});

// The stop's copy names what the operator loses, in the bot's own facts, and the session by the
// handle the worker allocated rather than by a title two sessions can share.
test('the stop confirmation names the session and what the stop costs', () => {
  const copy = stopSessionConfirmation(session({ name: 'claude-2', title: 'Reviewing' }));

  assert.strictEqual(copy.message, 'Stop session claude-2?');
  assert.strictEqual(copy.affirmative, 'Stop');
  assert.match(copy.detail, /removes the session and its slot/);
  assert.match(copy.detail, /not be restored/);
});

// --- the launch-folder picker (R25/D104) ------------------------------------------------------

// R25: no `/work/` prefix. The route answers the D087 display form already, so every candidate is
// its own label VERBATIM — nothing re-renders one and nothing decorates it.
test('every candidate is its own label, in the order the controller listed them', () => {
  const picks = launchFolderPicks(
    ['DesignAssistant', 'DesignAssistant/docs', 'KubeCoder'],
    'DesignAssistant'
  );

  assert.deepStrictEqual(picks, [
    { label: 'DesignAssistant', cwd: 'DesignAssistant' },
    { label: 'DesignAssistant/docs', cwd: 'DesignAssistant/docs' },
    { label: 'KubeCoder', cwd: 'KubeCoder' },
  ]);
  for (const pick of picks) {
    assert.ok(!pick.label.startsWith('/work/'), pick.label);
  }
});

// R5/V16: the configured folder is already among the candidates wherever it is a repo checkout,
// which is the common case — the picker lists the candidates and adds nothing. The compare is a
// plain string match because both sides arrive from one response in one display form.
test('the configured folder adds no row when the controller already listed it', () => {
  const picks = launchFolderPicks(['DesignAssistant', 'DesignAssistant/docs'], 'DesignAssistant/docs');

  assert.deepStrictEqual(picks, [
    { label: 'DesignAssistant', cwd: 'DesignAssistant' },
    { label: 'DesignAssistant/docs', cwd: 'DesignAssistant/docs' },
  ]);
});

// R5/V17: where it is not a candidate — a manifest `cwd` pointing outside the discovered
// checkouts — it is the picker's FIRST row, by its own path in the same display form, and it
// carries that path as the folder the start posts. Nothing labels it.
test('the configured folder is the first row, by its own path, when it is not a candidate', () => {
  const picks = launchFolderPicks(['DesignAssistant', 'KubeCoder'], 'scratch/spike');

  assert.deepStrictEqual(picks, [
    { label: 'scratch/spike', cwd: 'scratch/spike' },
    { label: 'DesignAssistant', cwd: 'DesignAssistant' },
    { label: 'KubeCoder', cwd: 'KubeCoder' },
  ]);
});

// An absolute configured folder — one outside `/work` entirely — reaches the picker in the form
// the route rendered it in, absolute and unaltered (D087).
test('a configured folder outside /work is listed absolute, verbatim', () => {
  const picks = launchFolderPicks(['DesignAssistant'], '/etc/kubecoder');

  assert.deepStrictEqual(picks[0], { label: '/etc/kubecoder', cwd: '/etc/kubecoder' });
});
