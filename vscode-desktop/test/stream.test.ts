import { test } from 'node:test';
import * as assert from 'node:assert';
import type { ControllerOutcome, StreamHandle } from '../lib/controller';
import type { SseFrame } from '../lib/sse';
import type { ConnectionState } from '../lib/stream';
import { FleetSession } from '../lib/stream';

// Yields until everything already pending has run: an awaited `setImmediate` fires after the
// microtask queue is drained, and every collaborator below answers in microtasks.
function settle(): Promise<void> {
  return new Promise((resolve) => setImmediate(resolve));
}

// One connection the session opened, as the controller's end of it: what the session did to it,
// and the two things a server can do back — deliver a frame, or end the connection.
interface OpenConnection {
  handle: StreamHandle;
  deliver(frame: SseFrame): void;
  end(): void;
  closes: number;
}

function openConnection(onFrame: (frame: SseFrame) => void): OpenConnection {
  let end: () => void = () => undefined;
  const closed = new Promise<void>((resolve) => {
    end = resolve;
  });
  const connection: OpenConnection = {
    handle: {
      closed,
      close: (): void => {
        connection.closes += 1;
        end();
      },
    },
    deliver: onFrame,
    end: (): void => end(),
    closes: 0,
  };
  return connection;
}

// What the collaborators answer, and how far the loop is allowed to run.
interface Script {
  // Per dial, in order; a dial past the end opens a connection.
  dials?: Array<'open' | ControllerOutcome<StreamHandle>>;
  // Per fetch, in order; a fetch past the end succeeds.
  seeds?: boolean[];
  // Frames the server delivers while the dial is still in flight — the connect seed, which the
  // controller writes into the same socket write as the response headers.
  dialFrames?: SseFrame[];
  // Leaves the first dial, or every fetch, in flight until released.
  holdDial?: boolean;
  holdSeed?: boolean;
  // A retry loop with no timer in it would spin forever, so the session is stopped after this
  // many gaps.
  stopAfterDelays?: number;
}

interface Recorder {
  session: FleetSession;
  // Every collaborator call, in the order the loop made them.
  order: string[];
  dials: number;
  seeds: number;
  frames: SseFrame[];
  states: ConnectionState[];
  delays: number[];
  connections: OpenConnection[];
  releaseDial(): void;
  releaseSeed(): void;
}

function scriptedSession(script: Script): Recorder {
  const stopAfter = typeof script.stopAfterDelays === 'number' ? script.stopAfterDelays : 5;
  let releaseDial: () => void = () => undefined;
  let releaseSeed: () => void = () => undefined;
  const dialGate = new Promise<void>((resolve) => {
    releaseDial = resolve;
  });
  const seedGate = new Promise<void>((resolve) => {
    releaseSeed = resolve;
  });

  const recorder: Recorder = {
    session: undefined as unknown as FleetSession,
    order: [],
    dials: 0,
    seeds: 0,
    frames: [],
    states: [],
    delays: [],
    connections: [],
    releaseDial,
    releaseSeed,
  };

  recorder.session = new FleetSession({
    connect: async (onFrame) => {
      const index = recorder.dials;
      recorder.dials += 1;
      recorder.order.push('connect');
      if (script.holdDial && index === 0) {
        await dialGate;
      }
      const scripted = script.dials ? script.dials[index] : undefined;
      if (scripted !== undefined && scripted !== 'open') {
        return scripted;
      }
      const connection = openConnection(onFrame);
      recorder.connections.push(connection);
      for (const frame of script.dialFrames || []) {
        connection.deliver(frame);
      }
      return { outcome: 'ok', body: connection.handle };
    },
    seed: async () => {
      const index = recorder.seeds;
      recorder.seeds += 1;
      recorder.order.push('seed');
      if (script.holdSeed) {
        await seedGate;
      }
      const answer = script.seeds ? script.seeds[index] : undefined;
      return answer === undefined ? true : answer;
    },
    onFrame: (frame) => {
      recorder.order.push('frame');
      recorder.frames.push(frame);
    },
    onConnection: (state) => recorder.states.push(state),
    sleep: (delayMs) => {
      recorder.delays.push(delayMs);
      if (recorder.delays.length >= stopAfter) {
        recorder.session.stop();
      }
      return Promise.resolve();
    },
    backoffFloorMs: 100,
    backoffCapMs: 400,
  });
  return recorder;
}

// R6: subscribe FIRST, then fetch. The stream opens carrying no snapshot, so the client's own
// read is what populates the panel — and it is issued only once the connection is up, so nothing
// published in between is lost.
test('the connection is opened before the fleet is fetched', async () => {
  const recorder = scriptedSession({});
  recorder.session.start();
  await settle();

  assert.deepStrictEqual(recorder.order, ['connect', 'seed']);
  assert.deepStrictEqual(recorder.states, ['connecting', 'connected']);
  recorder.session.stop();
});

// The other half of "either order": a change landing while the fetch is in flight queues on the
// open connection and is applied after it, in arrival order — never underneath it, where the
// fetch's older snapshot would win.
test('frames that arrive during the fetch are applied after it, in order', async () => {
  const recorder = scriptedSession({ holdSeed: true });
  recorder.session.start();
  await settle();

  const connection = recorder.connections[0];
  connection.deliver({ event: 'state', data: '{"envId":"a"}' });
  connection.deliver({ event: 'gone', data: '{"envId":"b"}' });
  assert.strictEqual(recorder.frames.length, 0);

  recorder.releaseSeed();
  await settle();

  assert.deepStrictEqual(recorder.order, ['connect', 'seed', 'frame', 'frame']);
  assert.deepStrictEqual(
    recorder.frames.map((frame) => frame.event),
    ['state', 'gone']
  );
  recorder.session.stop();
});

// The seed the controller sends on connect crosses the socket in the same write as the response
// headers, so the reader delivers it BEFORE the dial's promise resumes this loop — the queue is
// open from before the dial for that reason. A frame that got in front of the fetch would be
// erased by it: the fetch drops every session set on its way in (lib/fleet.ts).
test('frames delivered while the dial is still in flight queue behind the fetch', async () => {
  const recorder = scriptedSession({
    dialFrames: [{ event: 'sessions', data: '{"envId":"a","sessions":[]}' }],
  });
  recorder.session.start();
  await settle();

  assert.deepStrictEqual(recorder.order, ['connect', 'seed', 'frame']);
  assert.deepStrictEqual(recorder.frames, [
    { event: 'sessions', data: '{"envId":"a","sessions":[]}' },
  ]);
  recorder.session.stop();
});

test('frames after the fetch are applied as they arrive', async () => {
  const recorder = scriptedSession({});
  recorder.session.start();
  await settle();

  recorder.connections[0].deliver({ event: 'state', data: '{"envId":"a"}' });
  assert.deepStrictEqual(recorder.frames, [{ event: 'state', data: '{"envId":"a"}' }]);
  recorder.session.stop();
});

// A dropped connection is reopened, and the fetch behind it is what reconciles whatever moved
// while the window was away — there is no cursor and nothing is replayed.
test('a dropped connection is reopened and re-seeded', async () => {
  const recorder = scriptedSession({});
  recorder.session.start();
  await settle();

  recorder.connections[0].end();
  await settle();

  assert.deepStrictEqual(recorder.order, ['connect', 'seed', 'connect', 'seed']);
  assert.deepStrictEqual(recorder.states, ['connecting', 'connected', 'connecting', 'connected']);
  assert.deepStrictEqual(recorder.delays, [100]);
  recorder.session.stop();
});

// The gap doubles from the floor and stops at the cap: a controller that is down for an hour is
// dialled at the cap's cadence, not at an interval that keeps growing.
test('the backoff doubles from the floor to the cap', async () => {
  const recorder = scriptedSession({
    dials: [
      { outcome: 'failed', reason: 'ECONNREFUSED' },
      { outcome: 'failed', reason: 'ECONNREFUSED' },
      { outcome: 'failed', reason: 'ECONNREFUSED' },
      { outcome: 'failed', reason: 'ECONNREFUSED' },
      { outcome: 'failed', reason: 'ECONNREFUSED' },
    ],
  });
  recorder.session.start();
  await settle();

  assert.deepStrictEqual(recorder.delays, [100, 200, 400, 400, 400]);
  // A dial that never opened leaves the indicator saying so for the whole of it.
  assert.deepStrictEqual(new Set(recorder.states), new Set(['connecting', 'idle']));
});

// A connection that opens resets the gap, so the drop after a long outage retries at once rather
// than at the cadence the outage left behind.
test('a connection that opens resets the backoff', async () => {
  const recorder = scriptedSession({ dials: [{ outcome: 'failed', reason: 'ECONNREFUSED' }] });
  recorder.session.start();
  await settle();

  recorder.connections[0].end();
  await settle();

  assert.deepStrictEqual(recorder.delays, [100, 100]);
  recorder.session.stop();
});

// A refused credential ENDS the session: the caller has already put the panel in its first-run
// state, and re-dialling with a credential the controller turned down is noise. The way back is a
// new credential, which starts a new session.
test('a refused credential ends the session rather than retrying it', async () => {
  const recorder = scriptedSession({ dials: [{ outcome: 'unauthenticated' }] });
  recorder.session.start();
  await settle();

  assert.strictEqual(recorder.dials, 1);
  assert.deepStrictEqual(recorder.delays, []);
  assert.deepStrictEqual(recorder.states, ['connecting', 'idle']);
});

// A fetch that fails makes the connection behind it useless — the window would hold an open
// stream over an empty panel — so it is dropped and the whole sequence retried.
test('a fetch that fails drops the connection and retries', async () => {
  const recorder = scriptedSession({ seeds: [false] });
  recorder.session.start();
  await settle();

  assert.strictEqual(recorder.connections[0].closes, 1);
  assert.deepStrictEqual(recorder.order, ['connect', 'seed', 'connect', 'seed']);
  // Never `connected`: the fleet was not read, so nothing was rendered off it.
  assert.deepStrictEqual(recorder.states, ['connecting', 'connecting', 'connected']);
  recorder.session.stop();
});

// Disposal ends the connection now: an unloaded extension leaves no socket behind, and the loop
// it was running does not open another.
test('stopping closes the open connection and opens nothing else', async () => {
  const recorder = scriptedSession({});
  recorder.session.start();
  await settle();

  recorder.session.stop();
  await settle();

  assert.strictEqual(recorder.connections[0].closes, 1);
  assert.strictEqual(recorder.dials, 1);
  assert.strictEqual(recorder.states[recorder.states.length - 1], 'idle');
});

// The same, from inside a dial: the credential is refused while the connection is being opened,
// so the connection that lands belongs to a session that has already ended.
test('a connection handed back after the session stopped is closed', async () => {
  const recorder = scriptedSession({ holdDial: true });
  recorder.session.start();
  await settle();

  recorder.session.stop();
  recorder.releaseDial();
  await settle();

  assert.strictEqual(recorder.connections[0].closes, 1);
  assert.strictEqual(recorder.seeds, 0);
  assert.strictEqual(recorder.dials, 1);
});

// Republishing `ready` — which every credential entry does — must not leave the window holding
// two connections.
test('starting a running session opens nothing new', async () => {
  const recorder = scriptedSession({});
  recorder.session.start();
  recorder.session.start();
  await settle();
  recorder.session.start();
  await settle();

  assert.strictEqual(recorder.dials, 1);
  recorder.session.stop();
});

// A stopped session starts again from the floor — the way back in after a credential is entered.
test('a stopped session can be started again', async () => {
  const recorder = scriptedSession({});
  recorder.session.start();
  await settle();
  recorder.session.stop();
  recorder.session.start();
  await settle();

  assert.strictEqual(recorder.dials, 2);
  assert.strictEqual(recorder.seeds, 2);
  recorder.session.stop();
});
