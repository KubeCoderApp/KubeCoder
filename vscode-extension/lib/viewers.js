'use strict';

// vscode-free viewer-presence reporter (slice 108): the extension half of the worker's
// phantom-attach reaper. While this window is connected it POSTs the tmux client pids of
// the session panels it has open to the worker's unauthenticated localhost surface
// (POST http://127.0.0.1:44556/local/viewers, D071) — on a heartbeat, and on panel
// open/close through report(). The worker stamps each pid as claimed now; a client that
// was claimed and then goes unclaimed past its grace window is a phantom and is detached.
//
// **The silence is the signal.** When the window goes away — tab closed, laptop asleep,
// network blip — the extension host stops running and the reports simply stop. There is
// no goodbye to send, and a failed report is not worth retrying: the next heartbeat is
// one interval away and the worker's grace window is six of them.
//
// The pid set is the whole payload (`{"pids":[…]}`). The extension reports what it alone
// knows — which panels its window has open — and the worker resolves the client and its
// session from tmux, which is authoritative.
//
// It never throws (EX-03/EX-08): the worker may not be serving yet, or may be an older
// build that 404s the route. Every failure names its cause once — those two conditions
// persist, so a cause that repeats across heartbeats is not logged again until it
// changes — and the heartbeat keeps running.

const http = require('node:http');

const DEFAULT_TIMEOUT_MS = 1500;

function timeoutOf(options) {
  return options && typeof options.timeoutMs === 'number' ? options.timeoutMs : DEFAULT_TIMEOUT_MS;
}

// The ruled heartbeat: six reports missed before the worker's 30s grace window elapses,
// which is well past any event-loop stall and still stops a session falsely reporting
// itself connected within half a minute of a real disconnect.
const DEFAULT_INTERVAL_MS = 5000;

// The pids a report may carry. `Terminal.processId` resolves to a number; anything that
// is not a positive integer is dropped rather than reported. A snapshot that names nothing is
// still a valid report: claims union in the worker, so an empty set clears nothing and
// the claims it does not name simply age out.
function viewerPids(processIds) {
  const pids = [];
  for (const value of processIds || []) {
    if (Number.isInteger(value) && value > 0 && !pids.includes(value)) {
      pids.push(value);
    }
  }
  return pids;
}

function describe(err) {
  return err && err.message ? err.message : String(err);
}

// The marker for a panel that would not give its pid up. `Terminal.processId` is
// host-owned and may reject or never settle at all — a panel whose process failed to
// launch — so each panel is read on its own and each report waits under the same bound
// as the HTTP leg. One panel that cannot answer must never discard the pids that did: a
// report naming nothing claims nothing, and six such heartbeats are what the worker
// detaches every claimed client in this window on.
const UNREADABLE = Symbol('unreadable panel pid');

// One panel's pid read, held for as long as the panel is open. A reaction attached to a
// thenable that never settles is held by that thenable for as long as it lives, and the
// host owns this one — nothing on this side can detach it. So a panel is read ONCE and
// every later report takes its answer off this record rather than subscribing again:
// what the host holds is then bounded by the panels this window has open, where
// subscribing per report made it grow with the window's uptime at the heartbeat's rate.
//
// A report that gives up on a slow panel leaves the read running, and the pid that
// arrives late is claimed by the next report — a panel that stays unclaimed is a phantom
// the worker's reaper detaches, which is a worse fault than the wait.
function panelPid(read) {
  const waiters = new Set();
  let answer = UNREADABLE;
  let settled = false;

  function settle(value) {
    if (settled) {
      return;
    }
    settled = true;
    answer = value;
    const pending = Array.from(waiters);
    waiters.clear();
    for (const waiter of pending) {
      waiter(value);
    }
  }

  Promise.resolve(read()).then(settle, () => settle(UNREADABLE));

  function pid(timeoutMs) {
    if (settled) {
      return answer;
    }
    // The waiter is dropped on both ways out, so a panel that will not answer costs one
    // subscription per report IN FLIGHT rather than one per report ever made.
    return new Promise((resolve) => {
      function waiter(value) {
        clearTimeout(timer);
        resolve(value);
      }
      const timer = setTimeout(() => {
        waiters.delete(waiter);
        resolve(UNREADABLE);
      }, timeoutMs);
      waiters.add(waiter);
    });
  }

  // The waiter set is private to this closure and its shrinking has no effect a caller of
  // startViewerReporter can observe, so dropping the removal above would cost nothing that
  // any test could see. This is what a test reads instead: an inspection property, not a
  // control — reading it moves nothing.
  pid.waiterCount = () => waiters.size;
  return pid;
}

// One report. Resolves with the failure cause, or null on the worker's 204 — the caller
// logs, so this stays a pure statement of what happened. It NEVER rejects.
//
// The promise settles exactly once and every terminal path removes the listeners and
// destroys the request, the lib/sessions.js cleanup pattern: the 'error' listener stays
// attached deliberately, because destroying a request can emit a late 'error' and an
// http.ClientRequest carrying none throws it as an unhandled exception.
//
// The localhost surface carries NO bearer token by design — the 127.0.0.1 bind is the
// security boundary (D071).
function postViewers(options, pids) {
  const host = (options && options.host) || '127.0.0.1';
  const port = (options && options.port) || 44556;
  const path = (options && options.path) || '/local/viewers';
  const timeoutMs = timeoutOf(options);
  const body = JSON.stringify({ pids });

  return new Promise((resolve) => {
    let settled = false;

    const req = http.request({
      host,
      port,
      path,
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'content-length': Buffer.byteLength(body),
      },
    });

    function cleanup() {
      req.removeListener('response', onResponse);
      req.removeListener('timeout', onTimeout);
      req.destroy();
    }

    function settle(reason) {
      if (settled) {
        return;
      }
      settled = true;
      cleanup();
      resolve(reason);
    }

    function onResponse(res) {
      // Nothing to read back — the worker answers 204 with no body — so drain and settle.
      res.resume();
      settle(res.statusCode === 204 ? null : 'non-204 status ' + res.statusCode);
    }

    function onError(err) {
      settle('request error: ' + describe(err));
    }

    function onTimeout() {
      settle('timeout after ' + timeoutMs + 'ms');
    }

    req.on('response', onResponse);
    req.on('error', onError);
    req.setTimeout(timeoutMs, onTimeout);

    req.end(body);
  });
}

// startViewerReporter begins the heartbeat and returns { report, stop }. `collect()`
// yields one entry per open panel — `{ key, read }`, where `key` identifies the panel
// across reports and `read()` hands over its pid thenable — and it is re-run per report,
// so nothing here caches a panel set that a close event has already retired. Each
// panel's `read()` is invoked on the first report that names it and never again.
//
// Reports are idempotent full snapshots, so two in flight at once need no coalescing:
// the later claim simply re-stamps pids the earlier one named, and a pid neither names
// ages out. The disposable stops the heartbeat and makes every later report a no-op.
function startViewerReporter(options) {
  const collect = options && options.collect;
  const intervalMs =
    options && typeof options.intervalMs === 'number' ? options.intervalMs : DEFAULT_INTERVAL_MS;
  const timeoutMs = timeoutOf(options);

  let stopped = false;
  // The cause last warned. A clean report clears it, so a cause that returns is named
  // again; one that simply persists is not repeated every five seconds for the life of
  // the window.
  let warned = null;

  // One read per open panel, keyed by the identity collect() gave it. Rebuilt from every
  // collect(), so a panel that closed drops out of it with its read.
  let reads = new Map();

  function readPanels(panels) {
    const open = new Map();
    for (const panel of panels || []) {
      open.set(panel.key, reads.get(panel.key) || panelPid(panel.read));
    }
    reads = open;
    return Array.from(open.values());
  }

  function note(reason) {
    if (reason === warned) {
      return;
    }
    warned = reason;
    if (reason) {
      console.warn('[kubecoder-session-restore] viewer report failed: ' + reason);
    }
  }

  function report() {
    if (stopped) {
      return Promise.resolve();
    }
    return Promise.resolve()
      .then(() => collect())
      .then((panels) => Promise.all(readPanels(panels).map((pid) => pid(timeoutMs))))
      .then((values) => {
        if (stopped) {
          return null;
        }
        const unreadable = values.filter((value) => value === UNREADABLE).length;
        const dropped =
          unreadable === 0
            ? null
            : 'left ' +
              unreadable +
              ' of ' +
              values.length +
              ' panels unclaimed: pid read did not answer';
        return postViewers(options, viewerPids(values)).then((failure) => failure || dropped);
      })
      .catch((err) => 'panel read failed: ' + describe(err))
      .then(note);
  }

  const timer = setInterval(report, intervalMs);
  // The first report goes out immediately rather than one interval late — the same
  // no-initial-delay shape as the SSE consumer's first connect.
  report();

  return {
    stop() {
      if (stopped) {
        return;
      }
      stopped = true;
      clearInterval(timer);
    },
    report,
  };
}

module.exports = { startViewerReporter, viewerPids, panelPid, DEFAULT_INTERVAL_MS };
