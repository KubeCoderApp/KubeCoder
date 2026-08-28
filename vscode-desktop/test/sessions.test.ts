import { test } from 'node:test';
import * as assert from 'node:assert';
import type { SessionListResponse, SessionView } from '../contracts/contracts';
import type { ControllerOutcome } from '../lib/controller';
import {
  SessionStore,
  displayCwd,
  relativeAge,
  sessionIcon,
  sessionRowId,
  sessionRows,
  sessionTooltip,
} from '../lib/sessions';
import type { EnvChild, NoticeRow, SessionRow } from '../lib/sessions';

function session(overrides?: Partial<SessionView>): SessionView {
  return {
    name: 'claude',
    title: 'Reviewing the deploy chart',
    state: 'running',
    mode: 'interactive',
    cwd: '/work/DesignAssistant',
    lastActivityAt: '2026-06-16T18:40:11Z',
    ...overrides,
  };
}

function ok(body: SessionListResponse): ControllerOutcome<SessionListResponse> {
  return { outcome: 'ok', body };
}

function notices(rows: EnvChild[]): NoticeRow[] {
  return rows.filter((row): row is NoticeRow => row.kind === 'notice');
}

function sessions(rows: EnvChild[]): SessionRow[] {
  return rows.filter((row): row is SessionRow => row.kind === 'session');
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
  assert.deepStrictEqual(sessionIcon(session()), { icon: 'sparkle', color: 'charts.green' });
  assert.deepStrictEqual(sessionIcon(session({ state: 'stopped' })), {
    icon: 'sparkle',
    color: 'disabledForeground',
  });
});

// The order is the worker's own: neither surface states another, so nothing is re-sorted here.
test('the sessions are the rows, in the order the worker listed them', () => {
  const rows = sessionRows(
    'env-a',
    ok({
      sessions: [
        session({ name: 'claude-2', title: 'Porting the title algorithm' }),
        session({ name: 'claude' }),
      ],
    })
  );

  assert.deepStrictEqual(
    sessions(rows).map((row) => row.session.name),
    ['claude-2', 'claude']
  );
  assert.deepStrictEqual(notices(rows), []);
});

// An env with no sessions says so in a row rather than collapsing to nothing: the operator opened
// this node and an empty answer is an answer.
test('an environment with no sessions shows a row saying so', () => {
  for (const body of [{ sessions: [] }, {}]) {
    const rows = sessionRows('env-a', ok(body));
    assert.strictEqual(rows.length, 1);
    assert.strictEqual(notices(rows)[0].label, 'No sessions');
  }
});

// A list that could not be read is a row too, and it names the cause — the reply to an action the
// operator took, which is not the notification delivery v1 leaves out (R31).
test('a refused session list is a row carrying the cause', () => {
  const rows = sessionRows('env-a', {
    outcome: 'problem',
    status: 409,
    type: 'conflict',
    problem: { type: 'conflict', title: 'Conflict', status: 409, detail: 'not running' },
  });

  assert.strictEqual(rows.length, 1);
  assert.strictEqual(notices(rows)[0].label, 'Sessions unavailable');
  assert.strictEqual(notices(rows)[0].description, 'Conflict — not running');
  assert.strictEqual(notices(rows)[0].icon.icon, 'warning');
});

// A child's id shares the tree's id space with the environment rows, whose ids are bare env-ids.
// Env-ids are DNS-label-safe, so the separator is what keeps the two apart.
test('a child row id cannot collide with an environment row id', () => {
  const envId = 'pvginkel-kubecoder-90d8b7';
  const rows = sessionRows(envId, ok({ sessions: [session()] }));

  assert.strictEqual(sessionRowId(envId, 'claude'), envId + '::claude');
  assert.strictEqual(sessions(rows)[0].envId, envId);
  // Every child id carries the separator, notices included, and an env-id carries none.
  assert.ok(!envId.includes(':'));
  for (const id of [sessionRowId(envId, 'claude'), notices(sessionRows(envId, ok({})))[0].id]) {
    assert.ok(id.startsWith(envId + '::'), id);
  }
});

// The hover says what the row's label and its folder do not: which slot, what state, which kind,
// the absolute path and how long ago it moved.
test('the hover carries the session beyond its label', () => {
  const now = Date.parse('2026-06-16T18:45:11Z');
  const value = sessionTooltip(session({ name: 'claude-2', mode: 'headless' }), now);

  assert.ok(value.startsWith('**Reviewing the deploy chart**'), value);
  assert.ok(value.includes('`claude-2` · Running · Headless'), value);
  assert.ok(value.includes('`/work/DesignAssistant`'), value);
  assert.ok(value.includes('Last activity: 5 minutes'), value);
});

// The title is free text lifted out of a Claude transcript: it is prose, not markup, and an
// underscore in it must not turn the rest of the hover into emphasis.
test('a title carrying markdown is escaped into the hover', () => {
  const value = sessionTooltip(session({ title: 'fix _the_ *thing*' }), Date.now());

  assert.ok(value.includes('**fix \\_the\\_ \\*thing\\***'), value);
});

// P5's rule, inherited: no hover this extension builds out of wire text may be flagged
// `supportThemeIcons`, so nothing the hover writes itself may look like a glyph either — and a
// `$(…)` off the wire has to reach the operator as text. A title escapes into the hover; a cwd
// sits in a code span, where markdown has no escape at all, so what keeps that one text is the
// absent flag (asserted over the wiring in test/extension.test.ts).
test('the hover writes no theme-icon sequence of its own', () => {
  assert.ok(!sessionTooltip(session(), Date.now()).includes('$('));

  const value = sessionTooltip(
    session({ title: 'run $(date)', cwd: '/work/$(date)' }),
    Date.now()
  );
  assert.ok(value.includes('run $\\(date\\)'), value);
  assert.ok(value.includes('`/work/$(date)`'), value);
});

// The store's fetch, as a test scripts it: one answer per env, and a count of what was asked.
function loader(answers: Map<string, SessionListResponse>, asked: string[]) {
  return (envId: string): Promise<ControllerOutcome<SessionListResponse>> => {
    asked.push(envId);
    return Promise.resolve(ok(answers.get(envId) || { sessions: [] }));
  };
}

// The cache is the whole no-refresh-button policy: the host re-reads an expanded node's children
// on every one of the re-renders a moving fleet fires, and the controller must not see one call
// per fold.
test('a held list answers without going back to the controller', async () => {
  const asked: string[] = [];
  const store = new SessionStore(loader(new Map(), asked));

  const first = await store.children('env-a');
  assert.deepStrictEqual(store.children('env-a'), first);
  assert.deepStrictEqual(store.children('env-a'), first);

  assert.deepStrictEqual(asked, ['env-a']);
});

// Two renders inside one read share it: a fold that lands while the answer is in flight must not
// open a second call.
test('a read in flight is shared rather than reissued', async () => {
  const asked: string[] = [];
  const store = new SessionStore(loader(new Map(), asked));

  const [first, second] = await Promise.all([store.children('env-a'), store.children('env-a')]);

  assert.deepStrictEqual(first, second);
  assert.deepStrictEqual(asked, ['env-a']);
});

// Collapsing a row drops its list, which is what makes the next expansion the read (R11).
test('a forgotten environment is read again', async () => {
  const asked: string[] = [];
  const store = new SessionStore(loader(new Map(), asked));

  await store.children('env-a');
  store.forget('env-a');
  await store.children('env-a');

  assert.deepStrictEqual(asked, ['env-a', 'env-a']);
});

// A re-seed or a cleared fleet drops every list: nothing the window holds survives it.
test('clearing drops every held list', async () => {
  const asked: string[] = [];
  const store = new SessionStore(loader(new Map(), asked));

  await store.children('env-a');
  await store.children('env-b');
  store.clear();
  await store.children('env-a');
  await store.children('env-b');

  assert.deepStrictEqual(asked, ['env-a', 'env-b', 'env-a', 'env-b']);
});

// An answer that was in flight when the env's state moved is stale on arrival: it is handed to
// the render that asked for it and never cached, so the next fold reads afresh instead of showing
// the list from before the change.
test('an answer superseded while in flight is not cached', async () => {
  const asked: string[] = [];
  let release: (() => void) | undefined;
  const store = new SessionStore((envId) => {
    asked.push(envId);
    return new Promise((resolve) => {
      release = (): void =>
        resolve(ok({ sessions: [session({ title: 'the list from before' })] }));
    });
  });

  const reading = store.children('env-a');
  store.forget('env-a');
  (release as () => void)();
  const rows = await reading;
  assert.strictEqual(sessions(rows as EnvChild[])[0].session.title, 'the list from before');

  void store.children('env-a');
  assert.deepStrictEqual(asked, ['env-a', 'env-a']);
});
