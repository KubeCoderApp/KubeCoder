// The window's live subscription to the fleet (R5): one connection to the controller's
// `GET /stream`, held for as long as the window holds a credential the controller accepts, and
// reopened with capped backoff whenever it drops. The fleet's own state is pushed and never
// polled; there is no refresh (R11), so this loop is what keeps it honest — the environments and
// their session sets alike (lib/sessions.ts).
//
// Each attempt is subscribe, THEN fetch — the stream opens carrying no snapshot, so the client's
// own `GET /environments` is what populates it, and a change landing between the two is not lost:
// frames that arrive before the fetch has landed — the connect seed among them — are QUEUED here
// and applied after it, in arrival order. That queue is also what lets the fetch drop every
// session set on its way in: the frames re-seeding them are behind it, never in front. That
// ordering is the whole of the convergence guarantee — a state frame carries the env
// whole, so a re-delivered one is a no-op and there is nothing to de-duplicate. A reconnect
// repeats the sequence, and its fetch is what reconciles whatever moved while the window was away.
//
// A refused credential ENDS the session rather than retrying it: the dial and the fetch both go
// through the caller's authenticated path, so a 401 has already put the panel in its first-run
// state, and re-dialling with a credential the controller has turned down is noise. The way back
// is a new credential, which starts a new session.
//
// `vscode`-free: the dial, the fetch, what a frame means and what the status bar says are all the
// caller's, injected. Nothing here reaches the network directly either — lib/controller.ts opens
// the connection — so the loop is testable with no sockets at all.

import type { ControllerOutcome, StreamHandle } from './controller';
import type { SseFrame } from './sse';

// Backoff: start fast, double, cap. The cap is what a stale panel costs after a controller
// restart, so it is well short of the bot's 30s — this is a window an operator is looking at.
const BACKOFF_FLOOR_MS = 500;
const BACKOFF_CAP_MS = 10000;

// What the connection indicator shows (R8). `connecting` covers the first dial and every
// reconnect, and holds until the fetch behind it has landed — a panel with no rows in it yet is
// still connecting as far as the operator is concerned. `idle` is a session that is not running:
// no credential, or one the controller refused.
export type ConnectionState = 'idle' | 'connecting' | 'connected';

export interface FleetSessionOptions {
  // Opens one connection, delivering each parsed frame to the handler it is given. Resolves on
  // the response headers, never rejects.
  connect: (onFrame: (frame: SseFrame) => void) => Promise<ControllerOutcome<StreamHandle>>;
  // The client's own fetch, applied to whatever holds the fleet. `false` means the fleet could
  // not be read, which makes the open connection useless: it is dropped and retried.
  seed: () => Promise<boolean>;
  onFrame: (frame: SseFrame) => void;
  onConnection: (state: ConnectionState) => void;
  backoffFloorMs?: number;
  backoffCapMs?: number;
  // The gap itself. The default is a cancellable timer; a test injects one that records the
  // delay it was asked for and returns, so the backoff's shape is asserted rather than raced.
  sleep?: (delayMs: number) => Promise<void>;
}

// One attempt's verdict: open another connection after the backoff, or end the session.
type Attempt = 'retry' | 'halt';

export class FleetSession {
  private readonly floorMs: number;
  private readonly capMs: number;
  private backoffMs: number;
  private running = false;
  // Which run of the loop is the live one. A session stopped and started again — what entering a
  // credential does — leaves the old loop unwinding through its awaits, and `running` alone would
  // read the restart as its own permission to carry on, so the window would end up holding two
  // connections. Each run carries the generation it was started as and stops when it is no longer
  // it.
  private generation = 0;
  private handle: StreamHandle | null = null;
  private timer: NodeJS.Timeout | null = null;
  private wake: (() => void) | null = null;
  // Non-null only between a dial being issued and its seed landing: the frames that arrived in
  // that window, in arrival order.
  private queued: SseFrame[] | null = null;

  constructor(private readonly options: FleetSessionOptions) {
    this.floorMs =
      typeof options.backoffFloorMs === 'number' ? options.backoffFloorMs : BACKOFF_FLOOR_MS;
    this.capMs = typeof options.backoffCapMs === 'number' ? options.backoffCapMs : BACKOFF_CAP_MS;
    this.backoffMs = this.floorMs;
  }

  // Idempotent: a session already running is left alone, so republishing `ready` does not open a
  // second connection.
  start(): void {
    if (this.running) {
      return;
    }
    this.running = true;
    this.generation += 1;
    this.backoffMs = this.floorMs;
    void this.run(this.generation);
  }

  // Idempotent, and safe to call from inside an attempt — a 401 reaches here through the caller's
  // credential state while the attempt that carried it is still awaiting. The loop reads
  // `running` after every await, so it unwinds without opening anything else.
  stop(): void {
    if (!this.running) {
      return;
    }
    this.running = false;
    this.queued = null;
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    if (this.wake) {
      const wake = this.wake;
      this.wake = null;
      wake();
    }
    this.closeConnection();
    this.options.onConnection('idle');
  }

  private live(generation: number): boolean {
    return this.running && this.generation === generation;
  }

  private async run(generation: number): Promise<void> {
    while (this.live(generation)) {
      this.options.onConnection('connecting');
      const attempt = await this.attempt(generation);
      if (!this.live(generation)) {
        return;
      }
      if (attempt === 'halt') {
        this.stop();
        return;
      }
      await this.pause();
    }
  }

  private async attempt(generation: number): Promise<Attempt> {
    // Opened BEFORE the dial, not after it resolves: the controller writes its connect seed into
    // the same socket write as the response headers, and the reader delivers those frames ahead
    // of the microtask that resumes this line — so a queue opened below would let the seed
    // through in front of the fetch, which drops every session set on its way in (lib/fleet.ts).
    this.queued = [];
    const outcome = await this.options.connect((frame) => this.receive(frame));
    if (!this.live(generation)) {
      // Stopped while the dial was in flight — the connection it just handed back is nobody's.
      if (outcome.outcome === 'ok') {
        outcome.body.close();
      }
      return 'halt';
    }
    if (outcome.outcome !== 'ok') {
      this.queued = null;
      return outcome.outcome === 'unauthenticated' ? 'halt' : 'retry';
    }

    // Open. The stream carries no snapshot, so this is the floor for the backoff and the point
    // the client's own fetch is issued from.
    const handle = outcome.body;
    this.handle = handle;
    this.backoffMs = this.floorMs;
    const seeded = await this.options.seed();
    if (!this.live(generation)) {
      // stop() closed this connection on its way past.
      return 'halt';
    }
    if (!seeded) {
      this.closeConnection();
      return 'retry';
    }
    this.drain();
    this.options.onConnection('connected');

    await handle.closed;
    if (!this.live(generation)) {
      return 'halt';
    }
    this.handle = null;
    this.queued = null;
    return 'retry';
  }

  // Every frame this connection delivers, held until the fetch behind it has landed and passed
  // straight through afterwards.
  private receive(frame: SseFrame): void {
    if (this.queued) {
      this.queued.push(frame);
      return;
    }
    this.options.onFrame(frame);
  }

  private drain(): void {
    const queued = this.queued;
    this.queued = null;
    if (queued) {
      for (const frame of queued) {
        this.options.onFrame(frame);
      }
    }
  }

  private closeConnection(): void {
    const handle = this.handle;
    this.handle = null;
    this.queued = null;
    if (handle) {
      handle.close();
    }
  }

  // The gap before the next attempt: doubling, capped, and reset to the floor by every connection
  // that opens.
  private pause(): Promise<void> {
    const delayMs = this.backoffMs;
    this.backoffMs = Math.min(this.backoffMs * 2, this.capMs);
    const sleep = this.options.sleep;
    return sleep ? sleep(delayMs) : this.wait(delayMs);
  }

  // Cancellable: stop() resolves it, so a disposed window's loop ends now rather than at the end
  // of a backoff it is sitting out.
  private wait(delayMs: number): Promise<void> {
    return new Promise((resolve) => {
      this.wake = resolve;
      this.timer = setTimeout(() => {
        this.timer = null;
        this.wake = null;
        resolve();
      }, delayMs);
    });
  }
}
