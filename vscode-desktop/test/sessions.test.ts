import { test } from 'node:test';
import * as assert from 'node:assert';
import type { SessionListResponse, SessionView } from '../contracts/contracts';
import type { ControllerOutcome } from '../lib/controller';
import {
  SESSION_ATTACH_TOKEN,
  SESSION_STOP_TOKEN,
  SessionStore,
  displayCwd,
  launchFolderPicks,
  relativeAge,
  sessionContextValue,
  sessionIcon,
  sessionRowId,
  sessionRows,
  sessionTooltip,
  stopSessionConfirmation,
} from '../lib/sessions';
import type { EnvChild, NoticeRow, SessionRow } from '../lib/sessions';
import { SESSION_ROW_CONTEXT } from '../lib/views';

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

// The revalidation gap, stepped by hand: the loop's sleep ends only when the test opens it, so
// what the loop does between two gaps is asserted rather than raced.
function gaps() {
  const waiting: Array<() => void> = [];
  const delays: number[] = [];
  return {
    delays,
    sleeping: (): number => waiting.length,
    sleep: (delayMs: number): Promise<void> => {
      delays.push(delayMs);
      return new Promise<void>((resolve) => waiting.push(resolve));
    },
    // Ends the gap the loop is sitting in and waits out the round behind it: every answer here is
    // already in memory, so one macrotask is past the whole of it.
    step: async (): Promise<void> => {
      const wake = waiting.shift();
      assert.ok(wake !== undefined, 'nothing is sleeping');
      wake();
      await flush();
    },
  };
}

function flush(): Promise<void> {
  return new Promise((resolve) => setImmediate(resolve));
}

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

// Nothing on the wire announces a session — the env projection carries the boot session's tmux
// liveness and no more, and an unchanged projection is published to nobody — so an open row is
// kept honest by being read again: a session started from the TUI, the bot or another window
// reaches the panel within one gap, and there is no button to press instead (R11).
test('an open list is read again while the row stays open', async () => {
  const asked: string[] = [];
  const answers = new Map<string, SessionListResponse>([['env-a', { sessions: [session()] }]]);
  let changes = 0;
  const clock = gaps();
  const store = new SessionStore(loader(answers, asked), {
    changed: () => {
      changes += 1;
    },
    revalidateMs: 30000,
    sleep: clock.sleep,
  });

  store.setVisible(true);
  await store.children('env-a');
  answers.set('env-a', {
    sessions: [session(), session({ name: 'claude-2', title: 'a second session' })],
  });
  await clock.step();

  assert.deepStrictEqual(asked, ['env-a', 'env-a']);
  assert.deepStrictEqual(clock.delays, [30000, 30000]);
  assert.strictEqual(changes, 1);
  assert.deepStrictEqual(
    sessions(store.children('env-a') as EnvChild[]).map((row) => row.session.name),
    ['claude', 'claude-2']
  );
  store.dispose();
});

// The tree re-renders whole, so a list that came back what it already was fires nothing: an open
// panel on a quiet fleet rebuilds no rows.
test('a re-read that moved nothing re-renders nothing', async () => {
  const asked: string[] = [];
  let changes = 0;
  const clock = gaps();
  const store = new SessionStore(loader(new Map(), asked), {
    changed: () => {
      changes += 1;
    },
    revalidateMs: 30000,
    sleep: clock.sleep,
  });

  store.setVisible(true);
  const held = await store.children('env-a');
  await clock.step();

  assert.deepStrictEqual(asked, ['env-a', 'env-a']);
  assert.strictEqual(changes, 0);
  assert.deepStrictEqual(store.children('env-a'), held);
  store.dispose();
});

// A panel the operator cannot see is read for nobody. What it holds is therefore as old as the
// time it spent hidden, which is why coming back is a read of its own.
test('a hidden panel is read again not at all, and coming back is a read', async () => {
  const asked: string[] = [];
  const clock = gaps();
  const store = new SessionStore(loader(new Map(), asked), {
    revalidateMs: 30000,
    sleep: clock.sleep,
  });

  await store.children('env-a');
  await flush();
  assert.deepStrictEqual(asked, ['env-a']);
  assert.strictEqual(clock.sleeping(), 0);

  store.setVisible(true);
  await flush();
  assert.deepStrictEqual(asked, ['env-a', 'env-a']);

  store.setVisible(false);
  await clock.step();

  assert.deepStrictEqual(asked, ['env-a', 'env-a']);
  assert.strictEqual(clock.sleeping(), 0);
});

// Collapsing the row is what ends its re-reads: the list is gone, and the next expansion is the
// read that replaces it.
test('a collapsed row is read again no more', async () => {
  const asked: string[] = [];
  const clock = gaps();
  const store = new SessionStore(loader(new Map(), asked), {
    revalidateMs: 30000,
    sleep: clock.sleep,
  });

  store.setVisible(true);
  await store.children('env-a');
  store.forget('env-a');
  await clock.step();

  assert.deepStrictEqual(asked, ['env-a']);
  assert.strictEqual(clock.sleeping(), 0);
});

// An answer that arrives after the panel went is nobody's, and it takes the rest of the round
// with it: two open rows, and the second is not asked for at all.
test('a round stops where the panel goes', async () => {
  const asked: string[] = [];
  let changes = 0;
  let release: (() => void) | undefined;
  const clock = gaps();
  const store = new SessionStore(
    (envId) => {
      asked.push(envId);
      return new Promise((resolve) => {
        release = (): void => resolve(ok({ sessions: [session({ title: 'read too late' })] }));
      });
    },
    {
      changed: () => {
        changes += 1;
      },
      revalidateMs: 30000,
      sleep: clock.sleep,
    }
  );

  store.setVisible(true);
  const held = store.children('env-a');
  (release as () => void)();
  await held;
  void store.children('env-b');
  (release as () => void)();
  await flush();

  await clock.step();
  assert.deepStrictEqual(asked, ['env-a', 'env-b', 'env-a']);
  store.setVisible(false);
  (release as () => void)();
  await flush();

  assert.deepStrictEqual(asked, ['env-a', 'env-b', 'env-a']);
  assert.strictEqual(changes, 0);
});

// A row collapsed while its re-read was in flight keeps its list dropped: an answer cached now
// would put one back under a row that let go of it.
test('a re-read superseded while in flight is not cached', async () => {
  const asked: string[] = [];
  let release: (() => void) | undefined;
  const clock = gaps();
  const store = new SessionStore(
    (envId) => {
      asked.push(envId);
      return new Promise((resolve) => {
        release = (): void => resolve(ok({ sessions: [session({ title: 'the list from before' })] }));
      });
    },
    { revalidateMs: 30000, sleep: clock.sleep }
  );

  store.setVisible(true);
  const held = store.children('env-a');
  (release as () => void)();
  await held;

  await clock.step();
  store.forget('env-a');
  (release as () => void)();
  await flush();

  void store.children('env-a');
  assert.deepStrictEqual(asked, ['env-a', 'env-a', 'env-a']);
});

// Disposal ends the loop where it stands rather than at the end of the gap it is sitting out: an
// unloaded extension leaves no timer behind and asks the controller nothing more.
test('a disposed store reads nothing more', async () => {
  const asked: string[] = [];
  const store = new SessionStore(loader(new Map(), asked), { revalidateMs: 1 });

  store.setVisible(true);
  await store.children('env-a');
  store.dispose();
  await new Promise((resolve) => setTimeout(resolve, 20));

  assert.deepStrictEqual(asked, ['env-a']);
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

// --- the row's own verbs (R24/R26) -----------------------------------------------------------

// The kind marker leads, so an environment's buttons cannot reach a session row and a session's
// cannot reach an environment one.
test('a session row leads with its kind', () => {
  assert.ok(sessionContextValue(session(), true).startsWith(SESSION_ROW_CONTEXT + ' '));
  assert.ok(sessionContextValue(session(), false).startsWith(SESSION_ROW_CONTEXT + ' '));
});

// Stop is ungated: the route removes the session and its slot whatever its liveness, so it is what
// clears a stopped row too — the bot offers it on every session's detail for the same reason.
test('the stop token is on every session row', () => {
  for (const row of [
    session(),
    session({ state: 'stopped' }),
    session({ mode: 'headless' }),
    session({ mode: 'headless', state: 'stopped' }),
  ]) {
    for (const attached of [true, false]) {
      assert.ok(
        sessionContextValue(row, attached).split(' ').includes(SESSION_STOP_TOKEN),
        JSON.stringify(row) + ' offers no stop'
      );
    }
  }
});

// R26: the arrow is a tmux attach, so it needs all three — this window attached to that
// environment, an `interactive` session (the list is unified across both kinds and a headless one
// has no tmux at all), and a session that is running.
test('the attach token needs the window, the kind and the liveness', () => {
  const cases: Array<{ session: SessionView; attached: boolean; offered: boolean }> = [
    { session: session(), attached: true, offered: true },
    { session: session(), attached: false, offered: false },
    { session: session({ mode: 'headless' }), attached: true, offered: false },
    { session: session({ state: 'stopped' }), attached: true, offered: false },
    { session: session({ mode: 'headless', state: 'stopped' }), attached: true, offered: false },
  ];
  for (const row of cases) {
    assert.strictEqual(
      sessionContextValue(row.session, row.attached).split(' ').includes(SESSION_ATTACH_TOKEN),
      row.offered,
      JSON.stringify(row.session) + ' attached=' + row.attached
    );
  }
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
