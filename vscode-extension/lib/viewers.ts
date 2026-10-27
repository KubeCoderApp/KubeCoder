// vscode-free viewer-presence reporter (slice 108): the extension half of the worker's
// phantom-attach reaper. While this window is connected it POSTs the tmux client pids of
// the session panels it has open to the worker's unauthenticated localhost surface
// (POST http://127.0.0.1:44556/local/viewers, D071) — on a heartbeat, and on panel
// open/close through report(). The worker stamps each pid as claimed now; a client that
// was claimed and then goes unclaimed past its grace window is a phantom and is detached.
//
// **The silence is the signal, and the window probe is what makes it.** VS Code keeps a
// remote extension host running through its reconnection grace — 3 h, or 5 min once
// another window connects — timers included, so a window that was closed uncleanly, went
// to sleep or lost its network would go on reporting from here for hours. So every report
// first asks the window itself: a round trip through VS Code's extension-host→renderer
// channel, the call extension.ts hands in, raced against the probe timeout. A report goes
// out while the window has answered within the answer horizon — this report's call or an
// earlier one — and once the window has gone that long without answering, the reports
// stop. There is no goodbye to send, and a failed report is not worth retrying: the next
// heartbeat is one interval away and the worker's grace window is six of them.
//
// The pid set is the whole payload (`{"pids":[…]}`). The extension reports what it alone
// knows — which panels its window has open — and the worker resolves the client and its
// session from tmux, which is authoritative.
//
// It never throws (EX-03/EX-08): the worker may not be serving yet, or may be an older
// build that 404s the route. Every failure names its cause once — those two conditions
// persist, so a cause that repeats across heartbeats is not logged again until it
// changes — and the heartbeat keeps running.

import * as http from 'node:http';

// The viewer report, written to the wire by this module alone. It is one of exactly two
// shapes the extension touches that has no contract model behind it — the localhost route
// is worker-internal and Go-only — so it is declared here by ruling (slice 186) rather
// than generated. Nothing else in the extension may hand-write a wire shape.
export interface ViewerReport {
  pids: number[];
}

// Where to dial and how long to wait — the extension's own call options, not a wire shape.
export interface ViewerPostOptions {
  host?: string;
  port?: number;
  path?: string;
  timeoutMs?: number;
}

// One open panel, as collect() hands it over. `key` identifies the panel across reports
// and is only ever compared by identity — extension.ts passes the `vscode.Terminal`
// itself, a host value this module must not name — and `read()` hands over that panel's
// pid thenable, whose answer is carried unvalidated to viewerPids.
export interface ViewerPanel {
  key: unknown;
  read: () => unknown;
}

// `probe` is the window round trip, the host call itself: any answer it settles with is
// the window answering, a rejection is not. extension.ts passes a `setContext` of a
// private context key, which crosses to the renderer with a payload of a few bytes.
export interface ViewerReporterOptions extends ViewerPostOptions {
  collect: () => ViewerPanel[] | PromiseLike<ViewerPanel[]>;
  probe: () => unknown;
  intervalMs?: number;
  probeTimeoutMs?: number;
  answerHorizonMs?: number;
}

// The disposable the caller pushes into context.subscriptions, plus the off-heartbeat
// report the panel open/close events fire.
export interface ViewerReporter {
  stop(): void;
  report(): Promise<void>;
}

const DEFAULT_TIMEOUT_MS = 1500;

function timeoutOf(options: ViewerPostOptions): number {
  return typeof options.timeoutMs === 'number' ? options.timeoutMs : DEFAULT_TIMEOUT_MS;
}

// The ruled heartbeat: six reports missed before the worker's 30s grace window elapses,
// which is well past any event-loop stall.
export const DEFAULT_INTERVAL_MS = 5000;

// How long a report waits for the window to answer its probe. Well above the 3 s after
// which VS Code's RPC layer counts a peer unresponsive, so a busy window still answers in
// time, and under the worker's 30s grace window.
export const DEFAULT_PROBE_TIMEOUT_MS = 8000;

// How long the window counts as connected after its last answer. Chromium wakes a window
// left in the background once a minute and it answers only then, so this outlasts two
// missed wake-ups. A window that is truly gone keeps its panels claimed this long, plus
// the worker's 30s grace window.
export const DEFAULT_ANSWER_HORIZON_MS = 180000;

// The pids a report may carry. `Terminal.processId` resolves to a number; anything that
// is not a positive integer is dropped rather than reported. A snapshot that names nothing is
// still a valid report: claims union in the worker, so an empty set clears nothing and
// the claims it does not name simply age out.
//
// This is the parse boundary for a panel's answer: the host owns that value and nothing
// upstream of here checks it, which is why the argument is taken un-narrowed.
export function viewerPids(processIds?: readonly unknown[]): number[] {
  const pids: number[] = [];
  for (const value of processIds || []) {
    if (typeof value === 'number' && Number.isInteger(value) && value > 0 && !pids.includes(value)) {
      pids.push(value);
    }
  }
  return pids;
}

function describe(err: unknown): string {
  return err instanceof Error && err.message ? err.message : String(err);
}

// The marker for a panel that would not give its pid up. `Terminal.processId` is
// host-owned and may reject or never settle at all — a panel whose process failed to
// launch — so each panel is read on its own and each report waits under the same bound
// as the HTTP leg. One panel that cannot answer must never discard the pids that did: a
// report naming nothing claims nothing, and six such heartbeats are what the worker
// detaches every claimed client in this window on.
const UNREADABLE = Symbol('unreadable panel pid');

// One panel's pid read, held for as long as the panel is open. Answering `unknown` is the
// point: the value is whatever the host's thenable delivered, and viewerPids is where a
// pid is decided. A read that has already settled answers with the value in hand, one
// still in flight with a promise that resolves by `timeoutMs` at the latest — callers
// await either way.
export interface PanelPidReader {
  (timeoutMs: number): unknown;
  waiterCount(): number;
}

// A reaction attached to a thenable that never settles is held by that thenable for as
// long as it lives, and the host owns this one — nothing on this side can detach it. So a
// panel is read ONCE and every later report takes its answer off this record rather than
// subscribing again: what the host holds is then bounded by the panels this window has
// open, where subscribing per report made it grow with the window's uptime at the
// heartbeat's rate.
//
// A report that gives up on a slow panel leaves the read running, and the pid that
// arrives late is claimed by the next report — a panel that stays unclaimed is a phantom
// the worker's reaper detaches, which is a worse fault than the wait.
export function panelPid(read: () => unknown): PanelPidReader {
  const waiters = new Set<(value: unknown) => void>();
  let answer: unknown = UNREADABLE;
  let settled = false;

  function settle(value: unknown): void {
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

  function pid(timeoutMs: number): unknown {
    if (settled) {
      return answer;
    }
    // The waiter is dropped on both ways out, so a panel that will not answer costs one
    // subscription per report IN FLIGHT rather than one per report ever made.
    return new Promise<unknown>((resolve) => {
      function waiter(value: unknown): void {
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
  pid.waiterCount = (): number => waiters.size;
  return pid;
}

// One report's question to the window: resolves null when the window counts as connected,
// and the cause otherwise. It NEVER rejects.
export type WindowProbe = () => Promise<string | null>;

// The call in flight. `waiters` are the reports waiting on its answer, and it is null once
// the call is past its deadline or settled — nothing waits on it then.
interface ProbeCall {
  waiters: Array<(cause: string | null) => void> | null;
}

// A call to a window that is gone is neither answered nor rejected: VS Code queues it,
// resends it on reconnect and answers it then. So at most one call is ever outstanding —
// a report that finds one in flight waits on that call's answer up to the call's own
// deadline, and one that finds it past its deadline gives up at once.
//
// The window counts as connected while it has answered any call within `horizonMs`, so a
// report whose own call goes unanswered still resolves null on an earlier answer that
// recent. An answer that lands after its call's deadline answers no report, but it is the
// window answering all the same — the queued call a throttled background window answers
// at its wake-up, and the replay on reconnect — and it refreshes the horizon. A rejection
// is not an answer. Until the window first answers, only a report's own call can answer
// it.
export function windowProbe(
  call: () => unknown,
  timeoutMs: number,
  horizonMs: number
): WindowProbe {
  const unanswered = 'window did not answer within ' + timeoutMs + 'ms';
  let current: ProbeCall | null = null;
  // performance.now() at the window's last answer; null until it first answers.
  let answeredAt: number | null = null;

  function answeredRecently(): boolean {
    return answeredAt !== null && performance.now() - answeredAt <= horizonMs;
  }

  function issue(): ProbeCall {
    const pending: ProbeCall = { waiters: [] };
    current = pending;

    function finish(cause: string | null): void {
      const waiters = pending.waiters;
      pending.waiters = null;
      for (const waiter of waiters || []) {
        waiter(cause);
      }
    }

    const timer = setTimeout(() => finish(unanswered), timeoutMs);
    function settle(cause: string | null): void {
      clearTimeout(timer);
      current = null;
      finish(cause);
    }

    // The executor turns a call that throws into a rejection, so this never throws either.
    new Promise<unknown>((resolve) => resolve(call())).then(
      () => {
        answeredAt = performance.now();
        settle(null);
      },
      (err: unknown) => settle('window probe failed: ' + describe(err))
    );
    return pending;
  }

  function ask(): Promise<string | null> {
    const waiters = (current || issue()).waiters;
    if (!waiters) {
      return Promise.resolve(unanswered);
    }
    return new Promise<string | null>((resolve) => {
      waiters.push(resolve);
    });
  }

  return function probe(): Promise<string | null> {
    return ask().then((cause) => (cause === null || answeredRecently() ? null : cause));
  };
}

// One report. Resolves with the failure cause, or null on the worker's 204 — the caller
// logs, so this stays a pure statement of what happened. It NEVER rejects.
//
// The promise settles exactly once and every terminal path removes the listeners and
// destroys the request, the lib/sessions.ts cleanup pattern: the 'error' listener stays
// attached deliberately, because destroying a request can emit a late 'error' and an
// http.ClientRequest carrying none throws it as an unhandled exception.
//
// The localhost surface carries NO bearer token by design — the 127.0.0.1 bind is the
// security boundary (D071).
function postViewers(options: ViewerPostOptions, pids: number[]): Promise<string | null> {
  const host = options.host || '127.0.0.1';
  const port = options.port || 44556;
  const path = options.path || '/local/viewers';
  const timeoutMs = timeoutOf(options);
  const report: ViewerReport = { pids };
  const body = JSON.stringify(report);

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

    function cleanup(): void {
      req.removeListener('response', onResponse);
      req.removeListener('timeout', onTimeout);
      req.destroy();
    }

    function settle(reason: string | null): void {
      if (settled) {
        return;
      }
      settled = true;
      cleanup();
      resolve(reason);
    }

    function onResponse(res: http.IncomingMessage): void {
      // Nothing to read back — the worker answers 204 with no body — so drain and settle.
      res.resume();
      settle(res.statusCode === 204 ? null : 'non-204 status ' + res.statusCode);
    }

    function onError(err: unknown): void {
      settle('request error: ' + describe(err));
    }

    function onTimeout(): void {
      settle('timeout after ' + timeoutMs + 'ms');
    }

    req.on('response', onResponse);
    req.on('error', onError);
    req.setTimeout(timeoutMs, onTimeout);

    req.end(body);
  });
}

// startViewerReporter begins the heartbeat and returns { report, stop }. Each report asks
// the window through `probe` before it does anything else. `collect()` yields one entry
// per open panel — `{ key, read }`, where `key` identifies the panel across reports and
// `read()` hands over its pid thenable — and it is re-run per report, so nothing here
// caches a panel set that a close event has already retired. Each panel's `read()` is
// invoked on the first report that names it and never again.
//
// Reports are idempotent full snapshots, so two in flight at once need no coalescing:
// the later claim simply re-stamps pids the earlier one named, and a pid neither names
// ages out. The disposable stops the heartbeat, makes every later report a no-op and
// silences one already in flight.
export function startViewerReporter(options: ViewerReporterOptions): ViewerReporter {
  const collect = options.collect;
  const intervalMs =
    typeof options.intervalMs === 'number' ? options.intervalMs : DEFAULT_INTERVAL_MS;
  const timeoutMs = timeoutOf(options);
  const probe = windowProbe(
    options.probe,
    typeof options.probeTimeoutMs === 'number' ? options.probeTimeoutMs : DEFAULT_PROBE_TIMEOUT_MS,
    typeof options.answerHorizonMs === 'number'
      ? options.answerHorizonMs
      : DEFAULT_ANSWER_HORIZON_MS
  );

  let stopped = false;
  // The cause last warned. A clean report clears it, so a cause that returns is named
  // again; one that simply persists is not repeated every five seconds for the life of
  // the window.
  let warned: string | null = null;

  // One read per open panel, keyed by the identity collect() gave it. Rebuilt from every
  // collect(), so a panel that closed drops out of it with its read.
  let reads = new Map<unknown, PanelPidReader>();

  function readPanels(panels: ViewerPanel[]): PanelPidReader[] {
    const open = new Map<unknown, PanelPidReader>();
    for (const panel of panels) {
      open.set(panel.key, reads.get(panel.key) || panelPid(panel.read));
    }
    reads = open;
    return Array.from(open.values());
  }

  // A report in flight when stop() lands still settles, and settles silently: a post
  // stop() cannot abort is no reason for a disposed reporter to log.
  function note(reason: string | null): void {
    if (stopped || reason === warned) {
      return;
    }
    warned = reason;
    if (reason) {
      console.warn('[kubecoder-session-restore] viewer report failed: ' + reason);
    }
  }

  function claim(): Promise<string | null> {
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
      .catch((err: unknown) => 'panel read failed: ' + describe(err));
  }

  // The window answers first: unless the window counts as connected, a report posts
  // nothing and the panels are not even collected.
  function report(): Promise<void> {
    if (stopped) {
      return Promise.resolve();
    }
    return probe()
      .then((unanswered) => {
        if (stopped) {
          return null;
        }
        return unanswered === null ? claim() : unanswered;
      })
      .then(note);
  }

  const timer = setInterval(report, intervalMs);
  // The first report goes out immediately rather than one interval late — the same
  // no-initial-delay shape as the SSE consumer's first connect.
  report();

  return {
    stop(): void {
      if (stopped) {
        return;
      }
      stopped = true;
      clearInterval(timer);
    },
    report,
  };
}
