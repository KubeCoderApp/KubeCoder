// Unit coverage over lib/viewers.ts (slice 108): the viewer-presence reporter's payload,
// its heartbeat, its window probe and answer horizon, its disposal, and every failure path
// it has to survive. Real localhost servers on ephemeral ports, the fixture pattern the rest of the
// suite uses.

import { test } from 'node:test';
import * as assert from 'node:assert';
import * as http from 'node:http';
import type { AddressInfo } from 'node:net';
import {
  startViewerReporter,
  viewerPids,
  panelPid,
  windowProbe,
  DEFAULT_INTERVAL_MS,
  DEFAULT_PROBE_TIMEOUT_MS,
  DEFAULT_ANSWER_HORIZON_MS,
} from '../lib/viewers';
import type { ViewerPanel, ViewerReport } from '../lib/viewers';

// A server one test owns: the ephemeral port it bound, and the shutdown that lets the
// process exit.
interface StartedServer {
  port: number;
  close(): Promise<void>;
}

// What one recorded request keeps — the three reads the wire-shape assertions make off
// the request the reporter sent. Not a wire shape: the payload is ViewerReport, below.
interface RecordedRequest {
  method: string | undefined;
  url: string | undefined;
  headers: http.IncomingHttpHeaders;
}

// Start an http server on an ephemeral port (listen(0)) with a per-test handler. Mirrors
// test/sessions.test.ts's startServer.
function startServer(handler: http.RequestListener): Promise<StartedServer> {
  return new Promise<StartedServer>((resolve) => {
    const server = http.createServer(handler);
    server.listen(0, '127.0.0.1', () => {
      // A listening TCP server's address() is an AddressInfo; the union in the platform
      // types is the Unix-socket half of the same call.
      const { port } = server.address() as AddressInfo;
      resolve({
        port,
        close: () =>
          new Promise<void>((res) => {
            server.closeAllConnections();
            server.close(() => res());
          }),
      });
    });
  });
}

// A server that records every viewer report and answers the worker's 204. A recorded
// report is typed as ViewerReport because lib/viewers.ts is the sole writer of that
// shape, and what these tests assert is that it wrote it. `arrivals` takes the
// performance.now() at which each report landed.
function startViewerServer(
  reports: ViewerReport[],
  requests: RecordedRequest[],
  arrivals: number[] = []
): Promise<StartedServer> {
  return startServer((req, res) => {
    let raw = '';
    req.setEncoding('utf8');
    req.on('data', (chunk) => {
      raw += chunk;
    });
    req.on('end', () => {
      requests.push({ method: req.method, url: req.url, headers: req.headers });
      reports.push(JSON.parse(raw));
      arrivals.push(performance.now());
      res.writeHead(204);
      res.end();
    });
  });
}

function waitFor(predicate: () => boolean, timeoutMs?: number): Promise<void> {
  const deadline = Date.now() + (timeoutMs || 1000);
  return new Promise<void>((resolve, reject) => {
    const tick = (): void => {
      if (predicate()) {
        resolve();
      } else if (Date.now() > deadline) {
        reject(new Error('waitFor timed out'));
      } else {
        setTimeout(tick, 5);
      }
    };
    tick();
  });
}

function sleep(ms: number): Promise<void> {
  return new Promise<void>((resolve) => setTimeout(resolve, ms));
}

// One collect() entry, the shape extension.ts hands over per open panel: the panel's
// identity — compared across reports, the terminal object in production — and a call of
// its `Terminal.processId`.
function panel(key: unknown, read: () => unknown): ViewerPanel {
  return { key, read };
}

// The common case: a panel whose pid is already known. A fresh entry object per report,
// as extension.ts builds one, so the reporter's reuse can only come off the key.
function pidPanel(pid: number): ViewerPanel {
  return panel('panel-' + pid, () => Promise.resolve(pid));
}

// A thenable that never settles and counts the reactions attached to it. `then` takes no
// handler and answers nothing, which is what "never settles" means here — a reaction it
// is handed is counted and dropped, never run and never retained. The leak this counter pins is the count growing with the
// window's uptime rather than with its panels.
interface CountingThenable {
  reactions: number;
  then(): void;
}

function neverSettles(): CountingThenable {
  // The annotation is what lets `then` read the binding it is being assigned to.
  const thenable: CountingThenable = {
    reactions: 0,
    then() {
      thenable.reactions++;
    },
  };
  return thenable;
}

// The resolve a test captured out of a promise's executor. `new Promise` runs its
// executor synchronously, so the binding is assigned before the next statement — but a
// binding assigned in a callback is invisible to the compiler's flow analysis, so the
// narrowing is stated as an assertion here.
function announcer(resolve: ((pid: number) => void) | null): (pid: number) => void {
  assert.ok(resolve, 'the promise executor must have handed over its resolve');
  return resolve;
}

// The window probe of a connected window: answered at once.
function answers(): Promise<void> {
  return Promise.resolve();
}

// A window probe the test answers by hand. `calls` counts the host calls made; `answer()`
// answers every call made so far, and `answering` makes every later call answer at once.
interface HeldProbe {
  calls: number;
  answering: boolean;
  call(): Promise<void>;
  answer(): void;
}

function heldProbe(): HeldProbe {
  const held: Array<() => void> = [];
  const probe: HeldProbe = {
    calls: 0,
    answering: false,
    call() {
      probe.calls++;
      if (probe.answering) {
        return Promise.resolve();
      }
      return new Promise<void>((resolve) => {
        held.push(resolve);
      });
    },
    answer() {
      held.splice(0).forEach((resolve) => resolve());
    },
  };
  return probe;
}

// Capture console.warn so a deliberate failure path does not pollute the test output, and
// so the "did it name the cause" half of quiet-failure logging is assertable.
interface WarnCapture {
  lines: string[];
  restore(): void;
}

function captureWarn(): WarnCapture {
  const lines: string[] = [];
  const original = console.warn;
  console.warn = (line: unknown): void => {
    lines.push(String(line));
  };
  return {
    lines,
    restore() {
      console.warn = original;
    },
  };
}

// The payload is the pid set, and only what can be a pid.
test('viewerPids drops everything that is not a pid, and duplicates', () => {
  assert.deepStrictEqual(
    viewerPids([4102, undefined, 4102, null, 0, -3, '4104', 7.5, NaN, 4103]),
    [4102, 4103]
  );
  // No panels open is a legitimate report, not a reason to send nothing.
  assert.deepStrictEqual(viewerPids([]), []);
  assert.deepStrictEqual(viewerPids(undefined), []);
});

// The shipped heartbeat is the ruled one.
test('the default heartbeat is 5s — six reports inside the worker grace window', () => {
  assert.strictEqual(DEFAULT_INTERVAL_MS, 5000);
});

// Above VS Code's 3 s unresponsive threshold, under the worker's 30 s grace window.
test('the window probe waits 8s for its answer', () => {
  assert.strictEqual(DEFAULT_PROBE_TIMEOUT_MS, 8000);
});

// Two missed once-a-minute wake-ups of a background window, and no more.
test('the window counts as connected for 3 minutes after its last answer', () => {
  assert.strictEqual(DEFAULT_ANSWER_HORIZON_MS, 180000);
});

// The wire shape: POST {"pids":[…]} and no credential.
test('posts the collected pids as {pids:[…]} carrying no bearer token', async () => {
  const reports: ViewerReport[] = [];
  const requests: RecordedRequest[] = [];
  const srv = await startViewerServer(reports, requests);
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    path: '/local/viewers',
    intervalMs: 60000,
    collect: () => Promise.resolve([pidPanel(4102), pidPanel(4103)]),
  });
  try {
    await waitFor(() => reports.length >= 1);
    assert.deepStrictEqual(reports[0], { pids: [4102, 4103] });
    assert.strictEqual(requests[0].method, 'POST');
    assert.strictEqual(requests[0].url, '/local/viewers');
    assert.strictEqual(requests[0].headers['content-type'], 'application/json');
    // The localhost surface is token-free by design — the bind is the boundary (D071).
    assert.strictEqual(requests[0].headers.authorization, undefined);
  } finally {
    reporter.stop();
    await srv.close();
  }
});

// A window with no panels open still reports; an empty snapshot claims
// nothing rather than saying nothing.
test('reports an empty pid set when the window has no panels open', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 60000,
    collect: () => Promise.resolve([]),
  });
  try {
    await waitFor(() => reports.length >= 1);
    assert.deepStrictEqual(reports[0], { pids: [] });
  } finally {
    reporter.stop();
    await srv.close();
  }
});

// The heartbeat: reports keep coming, and each one re-reads the panel set.
test('the heartbeat re-collects and re-posts on every tick', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const sets: number[][] = [[4102], [4102, 4103], [4103]];
  let call = 0;
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 20,
    collect: () =>
      Promise.resolve(sets[Math.min(call++, sets.length - 1)].map((pid) => pidPanel(pid))),
  });
  try {
    await waitFor(() => reports.length >= 3);
    assert.deepStrictEqual(reports.slice(0, 3), [
      { pids: [4102] },
      { pids: [4102, 4103] },
      { pids: [4103] },
    ]);
  } finally {
    reporter.stop();
    await srv.close();
  }
});

// report() is the open/close path: it posts now, without waiting a tick.
test('report() posts immediately, off the heartbeat', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  let pids: number[] = [4102];
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 60000,
    collect: () => Promise.resolve(pids.map((pid) => pidPanel(pid))),
  });
  try {
    await waitFor(() => reports.length >= 1);
    pids = [4102, 4109];
    await reporter.report();
    assert.deepStrictEqual(reports[1], { pids: [4102, 4109] });
  } finally {
    reporter.stop();
    await srv.close();
  }
});

// stop() ends the heartbeat and every later report, and is idempotent. The
// silence after it is the signal the worker reaps on, so a reporter that only looked
// stopped would keep a dead window's clients claimed.
//
// The report already in flight when stop() lands is ordered, not waited out: a collect()
// the test controls parks every report at its first async leg, so none can post unless the
// test releases it. Releasing after stop() drives the parked report into report()'s
// post-read `stopped` check, which is where a straggler has to be swallowed.
test('stop() halts the heartbeat and makes a later report a no-op', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const intervalMs = 20;
  let collects = 0;
  let parking = true;
  const parked: Array<() => void> = [];
  const collect = (): Promise<ViewerPanel[]> => {
    collects++;
    return new Promise<ViewerPanel[]>((resolve) => {
      const release = () => resolve([pidPanel(4102)]);
      if (parking) {
        parked.push(release);
      } else {
        release();
      }
    });
  };
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    intervalMs,
    collect,
  });
  try {
    // The heartbeat is beating: the immediate report plus at least one tick. What was
    // released bounds what can post, so the count below is exact rather than a floor.
    await waitFor(() => parked.length >= 2);
    const beats = parked.splice(0);
    beats.forEach((release) => release());
    await waitFor(() => reports.length >= beats.length);
    assert.strictEqual(reports.length, beats.length);

    // One report held mid-chain across stop() — the straggler that used to decide this
    // test by arriving late.
    const inFlight = reporter.report();
    await waitFor(() => parked.length >= 1);
    reporter.stop();
    reporter.stop();
    const atStop = reports.length;

    // Every parked report resumes after stop() and posts nothing. Parking ends with the
    // release, so a report that reaches collect() afterwards cannot strand its promise;
    // inFlight's own promise settles once its chain has run the check.
    parking = false;
    parked.splice(0).forEach((release) => release());
    await inFlight;
    assert.strictEqual(reports.length, atStop);

    // A report started after stop() returns before collect() — the gate's early half.
    const atStopCollects = collects;
    await reporter.report();
    assert.strictEqual(collects, atStopCollects);
    assert.strictEqual(reports.length, atStop);

    // Nothing more posts once stop() has landed, however long this waits. It does not pin
    // clearInterval: report() returns on `stopped` before collect(), so a heartbeat still
    // armed would leave both counts exactly here too.
    await sleep(intervalMs * 3);
    assert.strictEqual(collects, atStopCollects);
    assert.strictEqual(reports.length, atStop);
  } finally {
    await srv.close();
  }
});

// A report in flight when stop() lands settles silently. Its failure used to be named after
// the stop, which is how a stopped reporter's late timeout landed in the next test's
// captured warnings and failed it.
test('a report in flight when stop() lands names no cause when it settles', async () => {
  const held: http.ServerResponse[] = [];
  const srv = await startServer((req, res) => {
    req.resume();
    req.on('end', () => held.push(res));
  });
  const warn = captureWarn();
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 60000,
    collect: () => [pidPanel(4102)],
  });
  try {
    // The immediate report, and one this test can await.
    const inFlight = reporter.report();
    await waitFor(() => held.length >= 2);
    reporter.stop();
    for (const res of held) {
      res.writeHead(500);
      res.end();
    }
    await inFlight;
    assert.deepStrictEqual(warn.lines, []);
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// The worker is not serving yet (or is an older build with no such route): the cause is
// named ONCE, not once per heartbeat — both conditions persist for the life of the
// window, and a beat that logged each one would be ~17k lines a day.
test('a refused connection names its cause once and does not stop the heartbeat', async () => {
  // Bind then close to obtain a port that is now free, so the connect is refused.
  const dead = await startServer(() => {});
  const deadPort = dead.port;
  await dead.close();

  const warn = captureWarn();
  let collects = 0;
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: deadPort,
    intervalMs: 20,
    collect: () => {
      collects++;
      return Promise.resolve([pidPanel(4102)]);
    },
  });
  try {
    // The re-collect is what proves the heartbeat survived the failure, since the
    // silence after the first warn is now the expected shape.
    await waitFor(() => collects >= 4);
    await waitFor(() => warn.lines.length >= 1);
    assert.match(warn.lines[0], /viewer report failed: request error: /);
    assert.strictEqual(warn.lines.length, 1, JSON.stringify(warn.lines));
  } finally {
    reporter.stop();
    warn.restore();
  }
});

// A worker that answers something other than 204.
test('a non-204 answer names the status', async () => {
  const srv = await startServer((req, res) => {
    req.resume();
    res.writeHead(404);
    res.end();
  });
  const warn = captureWarn();
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 60000,
    collect: () => Promise.resolve([pidPanel(4102)]),
  });
  try {
    await waitFor(() => warn.lines.length >= 1);
    assert.match(warn.lines[0], /viewer report failed: non-204 status 404/);
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// A worker that never answers: the request is bounded and torn down, so a
// stalled surface cannot leave a socket behind for the next heartbeat to pile onto.
test('a stalled worker times out and names the timeout', async () => {
  const srv = await startServer((req) => {
    req.resume();
  });
  const warn = captureWarn();
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    timeoutMs: 30,
    intervalMs: 60000,
    collect: () => Promise.resolve([pidPanel(4102)]),
  });
  try {
    await waitFor(() => warn.lines.length >= 1);
    assert.match(warn.lines[0], /viewer report failed: timeout after 30ms/);
    // A late event from the timeout-driven destroy must not log a second cause.
    await sleep(50);
    assert.strictEqual(warn.lines.length, 1);
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// The panel read itself is the caller's, over a host API: a collect() that fails
// outright is named and posts nothing, and the next tick tries again. A clean report in
// between clears the memo, so the same cause returning is named again rather than
// swallowed by the once-per-cause rule.
test('a failing collect posts nothing, names the cause and survives', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const warn = captureWarn();
  let fail = true;
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 20,
    collect: () =>
      fail ? Promise.reject(new Error('host went away')) : Promise.resolve([pidPanel(4102)]),
  });
  try {
    await waitFor(() => warn.lines.length >= 1);
    assert.match(warn.lines[0], /viewer report failed: panel read failed: host went away/);
    assert.deepStrictEqual(reports, []);
    fail = false;
    await waitFor(() => reports.length >= 1);
    assert.deepStrictEqual(reports[0], { pids: [4102] });
    fail = true;
    await waitFor(() => warn.lines.length >= 2);
    assert.match(warn.lines[1], /viewer report failed: panel read failed: host went away/);
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// One panel that cannot answer must not take the window's other pids down with it: the
// report used to be a single Promise.all over the host's thenables, so a panel whose
// process never reported a pid — a launch that failed — posted NOTHING at all, and six
// such heartbeats are a reap of every live panel in the window.
test('a panel whose pid never answers drops out; the rest of the window still reports', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const warn = captureWarn();
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    timeoutMs: 30,
    intervalMs: 60000,
    collect: () => [pidPanel(4102), panel('stuck', () => new Promise(() => {}))],
  });
  try {
    await waitFor(() => reports.length >= 1);
    assert.deepStrictEqual(reports[0], { pids: [4102] });
    // And the silence is not total: the operator meeting a reaped panel can see that a
    // pid read is what went missing.
    await waitFor(() => warn.lines.length >= 1);
    assert.match(warn.lines[0], /left 1 of 2 panels unclaimed: pid read did not answer/);
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// The reactions an unsettled read costs are a function of the panels this window has
// open, not of how long it has been open (slice 145). A pid read is host-owned: once a
// reaction is attached to a thenable that never settles, nothing on this side can detach
// it, so subscribing per heartbeat piled them up for the window's lifetime — ~10.8 MiB a
// day in a window left open for weeks.
test('a panel whose pid never settles is subscribed once, whatever the report count', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const warn = captureWarn();
  // The same thenable on every read, as `Terminal.processId` is for a given panel.
  const stuck = neverSettles();
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    timeoutMs: 20,
    intervalMs: 20,
    collect: () => [pidPanel(4102), panel('stuck', () => stuck)],
  });
  try {
    await waitFor(() => reports.length >= 5);
    assert.strictEqual(stuck.reactions, 1);
    // And the isolation the bound must not cost: the pids that answered still go out.
    assert.deepStrictEqual(reports.at(-1), { pids: [4102] });
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// The other half of that bound: what the reporter holds is exactly the panels the latest
// collect() named, so a closed panel's read is released with it.
test('a panel that closes takes its read with it', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  let reads = 0;
  let open = true;
  const openPanel = panel('a', () => {
    reads++;
    return Promise.resolve(4102);
  });
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 60000,
    collect: () => (open ? [openPanel] : []),
  });
  try {
    await waitFor(() => reports.length >= 1);
    await reporter.report();
    assert.strictEqual(reads, 1);

    open = false;
    await reporter.report();
    assert.deepStrictEqual(reports.at(-1), { pids: [] });

    open = true;
    await reporter.report();
    assert.strictEqual(reads, 2);
    assert.deepStrictEqual(reports.at(-1), { pids: [4102] });
  } finally {
    reporter.stop();
    await srv.close();
  }
});

// The bound is bought on the report, not on the read: giving up on a slow panel must not
// give up on the panel. A panel left permanently unclaimed is a phantom the worker's
// reaper detaches — a worse fault than the wait it saves.
test('a pid that arrives after a report gave up is claimed by the next report', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const warn = captureWarn();
  let announce: ((pid: number) => void) | null = null;
  const late = new Promise<number>((resolve) => {
    announce = resolve;
  });
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    timeoutMs: 20,
    intervalMs: 20,
    collect: () => [panel('late', () => late)],
  });
  try {
    await waitFor(() => reports.length >= 1);
    assert.deepStrictEqual(reports[0], { pids: [] });
    announcer(announce)(4102);
    await waitFor(() => reports.some((report) => report.pids.includes(4102)));
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// Same isolation for the read that fails fast rather than hanging.
test('a panel whose pid read rejects drops out of the report', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const warn = captureWarn();
  const reporter = startViewerReporter({
    probe: answers,
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 60000,
    collect: () => [
      panel('broken', () => Promise.reject(new Error('no process'))),
      pidPanel(4103),
    ],
  });
  try {
    await waitFor(() => reports.length >= 1);
    assert.deepStrictEqual(reports[0], { pids: [4103] });
    await waitFor(() => warn.lines.length >= 1);
    assert.match(warn.lines[0], /left 1 of 2 panels unclaimed/);
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// The growth guard on the pid record itself. A report that gives up on a slow panel drops
// its waiter, so a panel that never answers costs one subscription per report IN FLIGHT
// rather than one per report ever made — the whole point of reading a panel once. Nothing
// a caller of startViewerReporter can observe changes if that removal goes, which is why
// panelPid carries an inspection property and this test reads it directly.
test('a report that gives up on a slow panel drops its waiter', async () => {
  const pid = panelPid(() => new Promise(() => {})); // a read that never settles
  assert.strictEqual(pid.waiterCount(), 0);

  const first = pid(20);
  const second = pid(20);
  assert.strictEqual(pid.waiterCount(), 2); // both reports are waiting on the one read

  await Promise.all([first, second]);
  assert.strictEqual(pid.waiterCount(), 0); // …and neither is still held once it gave up

  await pid(20);
  assert.strictEqual(pid.waiterCount(), 0); // a later report leaves nothing behind either
});

// ---------------------------------------------------------------------------
// The window probe (slice 243) and its answer horizon (slice 248)
// ---------------------------------------------------------------------------

// Long enough that no probe test below outlives it unless it sets its own.
const LONG_HORIZON_MS = 60000;

test('a window that answers its probe answers the report', async () => {
  const probe = windowProbe(answers, 50, LONG_HORIZON_MS);
  assert.strictEqual(await probe(), null);
});

// A window that is gone never answers and never rejects: VS Code holds the call and
// resends it on reconnect. Hours of heartbeats must not each add a call to that queue.
test('a probe the window never answers gives up at its deadline and is sent once', async () => {
  const held = heldProbe();
  const probe = windowProbe(held.call, 20, LONG_HORIZON_MS);
  const first = probe();
  const second = probe();
  assert.strictEqual(held.calls, 1);
  assert.deepStrictEqual(await Promise.all([first, second]), [
    'window did not answer within 20ms',
    'window did not answer within 20ms',
  ]);

  // Past its deadline the call is still outstanding, so a later report gives up at once
  // rather than sending a second.
  assert.strictEqual(await probe(), 'window did not answer within 20ms');
  await sleep(40);
  assert.strictEqual(await probe(), 'window did not answer within 20ms');
  assert.strictEqual(held.calls, 1);
});

// The queued call a throttled window answers at its wake-up, and the replay on reconnect,
// land after every report waiting on them gave up. They answer none of those reports, but
// they are the window answering: the report after one asks the window again, and counts
// it connected on that answer although its own call goes unanswered — as does the report
// after that, which gives up on the outstanding call at once rather than sending another.
test('an answer after the deadline answers no report, and keeps the window connected', async () => {
  const held = heldProbe();
  const probe = windowProbe(held.call, 20, LONG_HORIZON_MS);
  assert.strictEqual(await probe(), 'window did not answer within 20ms');

  held.answer();
  await sleep(0);
  assert.strictEqual(await probe(), null);
  assert.strictEqual(held.calls, 2);
  assert.strictEqual(await probe(), null);
  assert.strictEqual(held.calls, 2);
});

// The horizon runs from the window's last answer: inside it a report counts the window
// connected whatever became of its own call, and past it a report is unanswered again.
test('the window stops counting as connected once the horizon passes without an answer', async () => {
  const held = heldProbe();
  held.answering = true;
  const probe = windowProbe(held.call, 20, 150);
  assert.strictEqual(await probe(), null);

  held.answering = false;
  assert.strictEqual(await probe(), null);
  await sleep(200);
  assert.strictEqual(await probe(), 'window did not answer within 20ms');
  assert.strictEqual(held.calls, 2);
});

// The panel open/close reports land beside a heartbeat: they wait on the call in flight
// rather than sending their own, and its answer answers all of them.
test('reports in flight together share one call and its answer', async () => {
  const held = heldProbe();
  const probe = windowProbe(held.call, 1000, LONG_HORIZON_MS);
  const waiting = [probe(), probe(), probe()];
  assert.strictEqual(held.calls, 1);
  held.answer();
  assert.deepStrictEqual(await Promise.all(waiting), [null, null, null]);
});

test('a probe call that rejects or throws is not an answer, and never throws', async () => {
  let fail: () => unknown = () => Promise.reject(new Error('host disposed'));
  let calls = 0;
  const probe = windowProbe(
    () => {
      calls++;
      return fail();
    },
    1000,
    LONG_HORIZON_MS
  );
  assert.strictEqual(await probe(), 'window probe failed: host disposed');

  fail = () => {
    throw new Error('no host');
  };
  assert.strictEqual(await probe(), 'window probe failed: no host');
  assert.strictEqual(calls, 2);
});

// A rejection inside the horizon still counts the window connected on its earlier answer,
// but it is no answer itself: the horizon keeps running from that answer. Had the
// rejection at ~200ms refreshed it, the one at ~400ms would still fall inside it.
test('a rejected probe does not refresh the horizon', async () => {
  let answering = true;
  const probe = windowProbe(
    () => (answering ? Promise.resolve() : Promise.reject(new Error('host disposed'))),
    1000,
    300
  );
  assert.strictEqual(await probe(), null);

  answering = false;
  await sleep(200);
  assert.strictEqual(await probe(), null);
  await sleep(200);
  assert.strictEqual(await probe(), 'window probe failed: host disposed');
});

// Before the window has answered once there is nothing to lean on. Every report is asked,
// the heartbeat's and report()'s alike: a window that has never answered posts nothing,
// collects nothing, and is named once however long it is gone.
test('a window that has never answered its probe sends no report', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const warn = captureWarn();
  const held = heldProbe();
  let collects = 0;
  const reporter = startViewerReporter({
    probe: held.call,
    host: '127.0.0.1',
    port: srv.port,
    probeTimeoutMs: 20,
    intervalMs: 10,
    collect: () => {
      collects++;
      return [pidPanel(4102)];
    },
  });
  try {
    await reporter.report();
    await reporter.report();
    await sleep(100);
    assert.deepStrictEqual(reports, []);
    assert.strictEqual(collects, 0);
    assert.strictEqual(held.calls, 1);
    assert.deepStrictEqual(warn.lines, [
      '[kubecoder-session-restore] viewer report failed: window did not answer within 20ms',
    ]);
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// The late answer posts nothing on its own, but it is the window answering: the next
// report — report()'s here, off the heartbeat — claims the window's panels on it although
// its own call goes unanswered.
test('a late answer to the probe posts nothing itself; the next report claims on it', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const warn = captureWarn();
  const held = heldProbe();
  const reporter = startViewerReporter({
    probe: held.call,
    host: '127.0.0.1',
    port: srv.port,
    probeTimeoutMs: 20,
    intervalMs: 60000,
    collect: () => [pidPanel(4102)],
  });
  try {
    await waitFor(() => warn.lines.length >= 1);
    held.answer();
    await sleep(50);
    assert.deepStrictEqual(reports, []);

    await reporter.report();
    assert.deepStrictEqual(reports, [{ pids: [4102] }]);
    assert.strictEqual(held.calls, 2);
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// A window that is truly gone — its client machine died or went to standby — answers
// nothing more. Its heartbeat goes on claiming its panels for the horizon after its last
// answer, then falls silent, warned once, with the one call it sent since still the only
// one outstanding.
test('claims stop once the window has gone the horizon without answering', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const warn = captureWarn();
  const held = heldProbe();
  held.answering = true;
  const reporter = startViewerReporter({
    probe: held.call,
    host: '127.0.0.1',
    port: srv.port,
    probeTimeoutMs: 20,
    intervalMs: 10,
    answerHorizonMs: 150,
    collect: () => [pidPanel(4102)],
  });
  // The first report's call is made inside startViewerReporter, so it alone is answered.
  held.answering = false;
  try {
    await waitFor(() => reports.length >= 4);
    assert.deepStrictEqual(warn.lines, []);

    await waitFor(() => warn.lines.length >= 1);
    await sleep(50);
    const seen = reports.length;
    await sleep(100);
    assert.strictEqual(reports.length, seen);
    assert.ok(reports.every((report) => report.pids.length === 1 && report.pids[0] === 4102));
    assert.deepStrictEqual(warn.lines, [
      '[kubecoder-session-restore] viewer report failed: window did not answer within 20ms',
    ]);
    assert.strictEqual(held.calls, 2);
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// A window left in the background is woken once a minute and answers only then, so most
// of its calls are answered late. Scaled down 200 times — the 5s heartbeat, the 8s probe
// deadline, the 3-minute horizon and a 4s wake-up each minute — its claims must never go
// the worker's 30s grace window without a report, over a run longer than the horizon
// plus that grace.
test('a throttled window answering once a minute never lets its claims lapse', async () => {
  const second = 5;
  const reports: ViewerReport[] = [];
  const arrivals: number[] = [];
  const srv = await startViewerServer(reports, [], arrivals);
  const held = heldProbe();
  held.answering = true;
  const reporter = startViewerReporter({
    probe: held.call,
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 5 * second,
    probeTimeoutMs: 8 * second,
    answerHorizonMs: 180 * second,
    collect: () => [pidPanel(4102)],
  });
  // The window was in front when the first report asked it, and is hidden from then on.
  held.answering = false;
  const wakeUps = setInterval(() => {
    held.answering = true;
    held.answer();
    setTimeout(() => {
      held.answering = false;
    }, 4 * second);
  }, 60 * second);
  try {
    await sleep(240 * second);
    reporter.stop();
    const stoppedAt = performance.now();

    assert.ok(reports.every((report) => report.pids.length === 1 && report.pids[0] === 4102));
    const gaps = arrivals.slice(1).map((at, i) => at - arrivals[i]);
    gaps.push(stoppedAt - arrivals[arrivals.length - 1]);
    assert.ok(
      Math.max(...gaps) < 30 * second,
      'claims lapsed: ' + Math.round(Math.max(...gaps)) + 'ms between reports'
    );
  } finally {
    clearInterval(wakeUps);
    reporter.stop();
    await srv.close();
  }
});

// A panel opening while the heartbeat's probe is in flight is reported on that probe's
// answer — the open is claimed at once, and still only one call is outstanding.
test('a report() beside a heartbeat in flight posts on the shared answer', async () => {
  const reports: ViewerReport[] = [];
  const srv = await startViewerServer(reports, []);
  const held = heldProbe();
  const reporter = startViewerReporter({
    probe: held.call,
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 60000,
    collect: () => [pidPanel(4102)],
  });
  try {
    const opened = reporter.report();
    assert.strictEqual(held.calls, 1);
    held.answer();
    await opened;
    await waitFor(() => reports.length >= 2);
    assert.deepStrictEqual(reports, [{ pids: [4102] }, { pids: [4102] }]);
    assert.strictEqual(held.calls, 1);
  } finally {
    reporter.stop();
    await srv.close();
  }
});
