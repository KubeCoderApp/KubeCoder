import { test } from 'node:test';
import * as assert from 'node:assert';
import type { Environment, SessionView, Timer } from '../contracts/contracts';
import { FleetStore, applyFrame, compareEnvironments, displayName } from '../lib/fleet';
import type { FleetChange } from '../lib/fleet';

// An environment as the fleet holds one. The store keys on `envId` and carries every other field
// through untouched, so the fixture states the two fields these assertions read and nothing else.
function environment(envId: string, name?: string | null): Environment {
  return { envId, name } as Environment;
}

// A store plus the change count its owner would be re-rendering on.
function storeWithCount(): { store: FleetStore; changes: () => number } {
  let changes = 0;
  const store = new FleetStore(() => {
    changes += 1;
  });
  return { store, changes: () => changes };
}

// One session as a `sessions` frame carries it. The store keys nothing off the fields, so the
// fixture states the name these assertions read and the rest of the required shape.
function view(name: string): SessionView {
  return {
    name,
    title: 'Reviewing the deploy chart',
    state: 'running',
    mode: 'interactive',
    cwd: '/work/DesignAssistant',
    lastActivityAt: '2026-08-01T09:00:00Z',
    working: false,
  };
}

function names(store: FleetStore, envId: string): string[] {
  return store.sessions(envId).map((session) => session.name);
}

function ids(store: FleetStore): string[] {
  return store.list().map((environment) => environment.envId);
}

// Captures what the ladder logged. Every assertion about a dropped frame reads this, since the
// one thing a log line must never carry is a payload.
function captureWarnings(run: () => void): string[] {
  const lines: string[] = [];
  const warn = console.warn;
  console.warn = (line: string): void => {
    lines.push(line);
  };
  try {
    run();
  } finally {
    console.warn = warn;
  }
  return lines;
}

test('the label is the name when it is set, and the env id when it is not', () => {
  assert.strictEqual(displayName(environment('env-a', 'alpha')), 'alpha');
  assert.strictEqual(displayName(environment('env-a', '')), 'env-a');
  assert.strictEqual(displayName(environment('env-a', null)), 'env-a');
  assert.strictEqual(displayName(environment('env-a')), 'env-a');
});

// The fetch is the reconcile (R6): it is adopted whole, so an env it does not carry is one that
// left while this window was not listening.
test('the fetch is adopted whole, dropping what it does not carry', () => {
  const { store, changes } = storeWithCount();
  store.seed([environment('env-a', 'alpha'), environment('env-b', 'bravo')]);
  store.seed([environment('env-b', 'bravo')]);

  assert.deepStrictEqual(ids(store), ['env-b']);
  assert.strictEqual(changes(), 2);
});

// An env the answer withheld is present, not gone, so the fetch is not a departure for it: the
// row this window holds survives the replacement whole, session set included, where an env
// genuinely missing from `items` is dropped.
test('a withheld environment keeps the row and the session set this window holds', () => {
  const { store } = storeWithCount();
  store.seed([environment('env-a', 'alpha'), environment('env-b', 'bravo')]);
  store.applySessions('env-a', [view('claude')]);
  store.seed([environment('env-b', 'renamed')], ['env-a']);

  assert.deepStrictEqual(ids(store), ['env-a', 'env-b']);
  assert.strictEqual(displayName(store.environment('env-a') as Environment), 'alpha');
  assert.strictEqual(displayName(store.environment('env-b') as Environment), 'renamed');
  assert.deepStrictEqual(names(store, 'env-a'), ['claude']);
  assert.deepStrictEqual(names(store, 'env-b'), []);
});

// An id is not a projection: there is nothing to draw a row from, so a withheld env this window
// has never held adds no placeholder and the fleet stays one short until its next state frame.
test('a withheld environment this window holds no row for is skipped, not adopted', () => {
  const { store } = storeWithCount();
  store.seed([environment('env-a', 'alpha')]);
  store.seed([environment('env-a', 'alpha')], ['env-b']);

  assert.deepStrictEqual(ids(store), ['env-a']);
  assert.strictEqual(store.environment('env-b'), undefined);
});

// The retained row is the last one this window saw and nothing more: the env's next frame
// replaces it, and its `gone` frame removes it, exactly as for a row the fetch carried.
test('a retained row is replaced by the next state frame and removed by a gone frame', () => {
  const { store } = storeWithCount();
  store.seed([environment('env-a', 'alpha')]);
  store.seed([], ['env-a']);
  store.applyState(environment('env-a', 'renamed'));
  assert.strictEqual(displayName(store.environment('env-a') as Environment), 'renamed');

  store.applyGone('env-a');
  assert.deepStrictEqual(ids(store), []);
});

// A `state` frame is a whole replacement for one env, and it touches no other.
test('a state frame replaces one environment whole', () => {
  const { store, changes } = storeWithCount();
  store.seed([environment('env-a', 'alpha'), environment('env-b', 'bravo')]);
  store.applyState(environment('env-a', 'renamed'));

  assert.strictEqual(displayName(store.environment('env-a') as Environment), 'renamed');
  assert.strictEqual(displayName(store.environment('env-b') as Environment), 'bravo');
  assert.strictEqual(changes(), 2);
});

// A `gone` frame carries the env-id and nothing else, and it rides the wire once per departure.
test('a gone frame removes the environment, and a second one is harmless', () => {
  const { store } = storeWithCount();
  store.seed([environment('env-a', 'alpha')]);
  store.applyGone('env-a');
  store.applyGone('env-a');

  assert.deepStrictEqual(ids(store), []);
});

// The set is whole and latest-wins per env, and it touches no other env's. An env no frame has
// arrived for holds none — which is the same answer as an env whose frame carried an empty set,
// and is why the connect seed sends one frame per env rather than staying silent on the empty
// ones.
test('a session set replaces one environment set whole, and no other', () => {
  const { store, changes } = storeWithCount();
  store.seed([environment('env-a', 'alpha'), environment('env-b', 'bravo')]);
  store.applySessions('env-a', [view('claude'), view('claude-2')]);
  store.applySessions('env-b', [view('claude-9')]);
  store.applySessions('env-a', [view('claude-3')]);

  assert.deepStrictEqual(names(store, 'env-a'), ['claude-3']);
  assert.deepStrictEqual(names(store, 'env-b'), ['claude-9']);
  assert.deepStrictEqual(names(store, 'env-c'), []);
  assert.strictEqual(changes(), 4);
});

// The env's departure is the last word on its set too: nothing further arrives for it, so a set
// left behind would be one no frame could ever correct.
test('a gone frame takes the environment session set with it', () => {
  const { store } = storeWithCount();
  store.seed([environment('env-a', 'alpha')]);
  store.applySessions('env-a', [view('claude')]);
  store.applyGone('env-a');

  assert.deepStrictEqual(names(store, 'env-a'), []);
});

// Both drops take the sets: a re-seed is a fresh connection, which re-sends every set behind it,
// and a cleared fleet is a credential the controller no longer accepts.
test('a re-seed and a clear both drop every session set', () => {
  const { store } = storeWithCount();
  store.seed([environment('env-a', 'alpha')]);
  store.applySessions('env-a', [view('claude')]);
  store.seed([environment('env-a', 'alpha')]);
  assert.deepStrictEqual(names(store, 'env-a'), []);

  store.applySessions('env-a', [view('claude')]);
  store.clear();
  assert.deepStrictEqual(names(store, 'env-a'), []);
});

// A state frame for an env the fetch never carried is not a mistake: the two converge in either
// order, so a frame that arrives first stands on its own.
test('a state frame for an unheld environment adds it', () => {
  const { store } = storeWithCount();
  store.applyState(environment('env-a', 'alpha'));

  assert.deepStrictEqual(ids(store), ['env-a']);
});

// The view renders what the store lists, so the order is the store's: by label, with the ids
// separating two envs that share one. Arrival order — the fetch's, then each frame's — is not
// an order at all.
test('rows are listed by label, with the env id breaking a tie', () => {
  const { store } = storeWithCount();
  store.seed([
    environment('env-c', 'charlie'),
    environment('env-a', 'alpha'),
    environment('env-b', 'bravo'),
  ]);
  store.applyState(environment('env-d', 'alpha'));

  assert.deepStrictEqual(ids(store), ['env-a', 'env-d', 'env-b', 'env-c']);
});

// The label order is natural: a run of digits compares as its number, so the tenth environment of
// a repo sorts after the second rather than between the first and the second. Labels the numeric
// comparison calls equal are still separated by their ids.
test('rows are listed in natural order, still total', () => {
  const { store } = storeWithCount();
  store.seed([
    environment('env-10', 'KubeCoder-10'),
    environment('env-2', 'KubeCoder-2'),
    environment('env-1', 'KubeCoder-1'),
    environment('env-b', 'KubeCoder-01'),
    environment('env-x', null),
  ]);

  assert.deepStrictEqual(ids(store), ['env-x', 'env-1', 'env-b', 'env-2', 'env-10']);
  assert.ok(compareEnvironments(environment('env-a', 'x-1'), environment('env-b', 'x-01')) < 0);
  assert.ok(compareEnvironments(environment('env-b', 'x-1'), environment('env-a', 'x-01')) > 0);
  assert.strictEqual(
    compareEnvironments(environment('env-a', 'x-1'), environment('env-a', 'x-1')),
    0
  );
});

test('clearing empties the fleet and re-renders', () => {
  const { store, changes } = storeWithCount();
  store.seed([environment('env-a', 'alpha')]);
  store.clear();

  assert.deepStrictEqual(ids(store), []);
  assert.strictEqual(changes(), 2);
});

test('a state frame is decoded and applied', () => {
  const { store } = storeWithCount();
  const warnings = captureWarnings(() => {
    applyFrame(store, { event: 'state', data: '{"envId":"env-a","name":"alpha"}' });
  });

  assert.deepStrictEqual(ids(store), ['env-a']);
  assert.strictEqual(displayName(store.environment('env-a') as Environment), 'alpha');
  assert.deepStrictEqual(warnings, []);
});

test('a gone frame is decoded and applied', () => {
  const { store } = storeWithCount();
  store.seed([environment('env-a', 'alpha')]);
  const warnings = captureWarnings(() => {
    applyFrame(store, { event: 'gone', data: '{"envId":"env-a"}' });
  });

  assert.deepStrictEqual(ids(store), []);
  assert.deepStrictEqual(warnings, []);
});

// The session frame is decoded and folded like the other two, and its payload's `sessions` is
// OPTIONAL on the wire: an env holding none carries the key not at all, which reads as the empty
// set rather than as a frame that could not be read.
test('a sessions frame is decoded and applied, key or no key', () => {
  const { store } = storeWithCount();
  const warnings = captureWarnings(() => {
    applyFrame(store, {
      event: 'sessions',
      data: '{"envId":"env-a","sessions":[{"name":"claude","title":"t","state":"running","mode":"interactive","cwd":"/work/x","lastActivityAt":"2026-08-01T09:00:00Z"}]}',
    });
  });

  assert.deepStrictEqual(names(store, 'env-a'), ['claude']);
  assert.deepStrictEqual(warnings, []);

  applyFrame(store, { event: 'sessions', data: '{"envId":"env-a"}' });
  assert.deepStrictEqual(names(store, 'env-a'), []);
});

// R31: v1 raises nothing on an agent's message — three open windows would raise it three times,
// and Telegram is where notifications still land.
test('a notification frame changes nothing and says nothing', () => {
  const { store, changes } = storeWithCount();
  store.seed([environment('env-a', 'alpha')]);
  const warnings = captureWarnings(() => {
    applyFrame(store, {
      event: 'notification',
      data: '{"envId":"env-a","message":"the agent is asking"}',
    });
  });

  assert.deepStrictEqual(ids(store), ['env-a']);
  assert.strictEqual(changes(), 1);
  assert.deepStrictEqual(warnings, []);
});

// Every subscriber is sent every enrollment announcement, and the frame carries the `requestId`
// guarding the enrolling machine's unauthenticated handoff. This client does not render the
// operator's prompt, so it drops the frame unread — and, since it never parses it, no log line it
// could emit has seen one.
test('an enrollment frame is dropped unread and never logged', () => {
  const { store, changes } = storeWithCount();
  const warnings = captureWarnings(() => {
    applyFrame(store, {
      event: 'enrollment',
      data: '{"requestId":"secret-request-id","name":"laptop","verificationCode":"123456"}',
    });
  });

  assert.deepStrictEqual(ids(store), []);
  assert.strictEqual(changes(), 0);
  assert.deepStrictEqual(warnings, []);
});

// A kind this build does not know reaches no handler at all rather than the last one's.
test('a frame of an unknown kind is ignored', () => {
  const { store, changes } = storeWithCount();
  const warnings = captureWarnings(() => {
    applyFrame(store, { event: 'weather', data: '{"envId":"env-a"}' });
  });

  assert.strictEqual(changes(), 0);
  assert.deepStrictEqual(warnings, []);
});

// A garbled stream is dropped and reported by KIND — the payload never reaches the log, on either
// arm, because a frame this ladder cannot read is one it cannot vouch for the contents of.
test('an undecodable or id-less frame is dropped, reported without its payload', () => {
  const { store, changes } = storeWithCount();
  const warnings = captureWarnings(() => {
    applyFrame(store, { event: 'state', data: '{"envId":' });
    applyFrame(store, { event: 'gone', data: '["env-a"]' });
    applyFrame(store, { event: 'state', data: '{"envId":""}' });
    applyFrame(store, { event: 'sessions', data: '{"envId":' });
  });

  assert.strictEqual(changes(), 0);
  assert.strictEqual(warnings.length, 4);
  for (const line of warnings) {
    assert.ok(!line.includes('envId'), line);
  }
});

// --- the timers ---------------------------------------------------------------------------------

// A timer as a `timer` frame carries one. The store keys on `timerId` and orders on the title and
// the repo, so the fixture states those and the rest of the required shape.
function timer(timerId: string, title: string, repo = 'KubeCoderApp/KubeCoder'): Timer {
  return {
    timerId,
    repo,
    title,
    prompt: 'Triage the inbox.',
    cron: '0 3 * * *',
    timezone: 'Europe/Amsterdam',
    createdAt: '2026-09-18T08:00:00Z',
    lastForcedStop: null,
    failedRuns: null,
    retryAt: null,
    inError: false,
  };
}

function timerIds(store: FleetStore): string[] {
  return store.timers().map((held) => held.timerId);
}

// A store plus every change its owner was handed, in order.
function storeWithChanges(): { store: FleetStore; changes: FleetChange[] } {
  const changes: FleetChange[] = [];
  const store = new FleetStore((change) => {
    changes.push(change);
  });
  return { store, changes };
}

// A `timer` frame is whole and latest-wins per timer, and it touches no other; the change names
// the timer, which is what tells the owner no environment moved.
test('a timer frame replaces one timer whole, and no other', () => {
  const { store, changes } = storeWithChanges();
  store.applyTimer(timer('t-1', 'Nightly triage'));
  store.applyTimer(timer('t-2', 'Weekly digest'));
  store.applyTimer(timer('t-1', 'Nightly sweep'));

  assert.strictEqual((store.timer('t-1') as Timer).title, 'Nightly sweep');
  assert.strictEqual((store.timer('t-2') as Timer).title, 'Weekly digest');
  assert.deepStrictEqual(changes, [
    { kind: 'timer', timerId: 't-1' },
    { kind: 'timer', timerId: 't-2' },
    { kind: 'timer', timerId: 't-1' },
  ]);
});

// A `timer-gone` rides the wire once per deletion — and a timer created and deleted before the
// window drained reaches it as the `timer-gone` alone, which is nothing to do and moves nothing.
test('a timer-gone removes the timer, and one for a timer not held moves nothing', () => {
  const { store, changes } = storeWithChanges();
  store.applyTimer(timer('t-1', 'Nightly triage'));
  store.applyTimerGone('t-1');
  store.applyTimerGone('t-1');
  store.applyTimerGone('t-9');

  assert.deepStrictEqual(timerIds(store), []);
  assert.strictEqual(store.timer('t-1'), undefined);
  assert.deepStrictEqual(changes, [
    { kind: 'timer', timerId: 't-1' },
    { kind: 'timer-gone', timerId: 't-1' },
  ]);
});

// The connect seed re-sends every timer the controller holds, behind the fetch (lib/stream.ts), so
// the fetch drops them all: a timer deleted while the window was not listening is not re-sent and
// is gone. A cleared fleet is a credential the controller no longer accepts, and takes them too.
test('a re-seed and a clear both drop every timer', () => {
  const { store } = storeWithChanges();
  store.applyTimer(timer('t-1', 'Nightly triage'));
  store.applyTimer(timer('t-2', 'Weekly digest'));
  store.seed([environment('env-a', 'alpha')], ['env-a']);
  assert.deepStrictEqual(timerIds(store), []);

  store.applyTimer(timer('t-2', 'Weekly digest'));
  store.clear();
  assert.deepStrictEqual(timerIds(store), []);
});

// The timers view renders what the store lists: by title, then by project — two projects can hold
// a timer titled alike — then by id. Arrival order is not an order at all.
test('timers are listed by title, then by repo, then by id', () => {
  const { store } = storeWithChanges();
  store.applyTimer(timer('t-4', 'Weekly digest'));
  store.applyTimer(timer('t-3', 'Nightly triage', 'KubeCoderApp/KubeCoder'));
  store.applyTimer(timer('t-2', 'Nightly triage', 'pvginkel/HelmCharts'));
  store.applyTimer(timer('t-1', 'Nightly triage', 'KubeCoderApp/KubeCoder'));

  assert.deepStrictEqual(timerIds(store), ['t-1', 't-3', 't-2', 't-4']);
});

test('a timer frame and a timer-gone frame are decoded and applied', () => {
  const { store, changes } = storeWithChanges();
  const warnings = captureWarnings(() => {
    applyFrame(store, {
      event: 'timer',
      data: JSON.stringify(timer('t-1', 'Nightly triage')),
    });
  });
  assert.deepStrictEqual(timerIds(store), ['t-1']);
  assert.strictEqual((store.timer('t-1') as Timer).title, 'Nightly triage');

  applyFrame(store, { event: 'timer-gone', data: '{"timerId":"t-1"}' });
  assert.deepStrictEqual(timerIds(store), []);
  assert.deepStrictEqual(
    changes.map((change) => change.kind),
    ['timer', 'timer-gone']
  );
  assert.deepStrictEqual(warnings, []);
});

// The timer rungs share the ladder's parse boundary: a frame that cannot be read, or that carries
// no timer id, is dropped and reported by kind — never by its payload, whose prompt is free text.
test('an undecodable or id-less timer frame is dropped, reported without its payload', () => {
  const { store, changes } = storeWithChanges();
  const warnings = captureWarnings(() => {
    applyFrame(store, { event: 'timer', data: '{"timerId":' });
    applyFrame(store, { event: 'timer', data: '{"timerId":"","prompt":"secret plans"}' });
    applyFrame(store, { event: 'timer-gone', data: '["t-1"]' });
    applyFrame(store, { event: 'timer', data: '{"envId":"env-a","prompt":"secret plans"}' });
  });

  assert.deepStrictEqual(changes, []);
  assert.deepStrictEqual(warnings, [
    '[kubecoder-desktop] timer frame dropped: invalid JSON',
    '[kubecoder-desktop] timer frame dropped: no timer id',
    '[kubecoder-desktop] timer-gone frame dropped: no timer id',
    '[kubecoder-desktop] timer frame dropped: no timer id',
  ]);
});

// The two channels do not cross: an environment frame moves no timer, and a timer frame no
// environment.
test('a timer frame moves no environment and an environment frame no timer', () => {
  const { store } = storeWithChanges();
  store.seed([environment('env-a', 'alpha')]);
  applyFrame(store, { event: 'timer', data: JSON.stringify(timer('env-a', 'Nightly triage')) });
  applyFrame(store, { event: 'gone', data: '{"envId":"env-a"}' });

  assert.deepStrictEqual(ids(store), []);
  assert.deepStrictEqual(timerIds(store), ['env-a']);
});
