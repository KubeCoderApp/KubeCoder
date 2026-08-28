import { test } from 'node:test';
import * as assert from 'node:assert';
import type { Environment } from '../contracts/contracts';
import { FleetStore, applyFrame, displayName } from '../lib/fleet';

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
  });

  assert.strictEqual(changes(), 0);
  assert.strictEqual(warnings.length, 3);
  for (const line of warnings) {
    assert.ok(!line.includes('envId'), line);
  }
});
