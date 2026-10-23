// The fleet this window holds, and what a stream frame does to it.
//
// The store is the environment view's whole model: the client's own `GET /environments` seeds it
// and the stream's frames move it (R6). A `state` frame is a WHOLE replacement for one env, a
// `sessions` frame a whole replacement for that env's Claude Code session set, and a `gone` frame
// removes both — frames are unidentified, coalescing and never replayed, so there is no cursor to
// keep, nothing to de-duplicate and no edit to track. Every mutation re-renders the view from what
// the store holds.
//
// Nothing fetches a session set: the controller sends one `sessions` frame per environment on
// connect, empty sets included, so what an env is holding is known from the moment its row is
// drawn (api/controller-api.md).
//
// The store holds the timers view's model too: every timer of every project, as its last `timer`
// frame carried it. Nothing fetches those either — the connect seed sends one `timer` frame per
// timer the controller holds — so they live and die with the seed and the clear exactly as the
// session sets do (lib/timers.ts is what one looks like as a row).
//
// `vscode`-free, like everything else under lib/: the store signals a change through the callback
// its owner hands it, so it runs under `node --test` with no host.

import type { Environment, EnvironmentSessions, SessionView, Timer } from '../contracts/contracts';
import type { SseFrame } from './sse';
import { compareTimers } from './timers';

// What moved, handed to the store's owner with every change. The kind decides which readings of
// the fleet moved with it — capacity is a function of which environments hold a pod and the
// attachment probe of which transports are up, and neither is a function of one env's session set
// or of a timer; no environment row is a function of a timer either. `cleared` is the one change
// that must not send the window back to the controller — it is the credential going.
export type FleetChange =
  | { kind: 'seeded' }
  | { kind: 'cleared' }
  | { kind: 'state'; envId: string }
  | { kind: 'sessions'; envId: string }
  | { kind: 'gone'; envId: string }
  | { kind: 'timer'; timerId: string }
  | { kind: 'timer-gone'; timerId: string };

// The row's label: the env's name when it is set, else its env-id — the fleet-wide rule of
// record (`display_label_or`, bot/src/kubecoder_bot/render.py:188). Both `null` and the empty
// string are unset.
export function displayName(env: Environment): string {
  return typeof env.name === 'string' && env.name !== '' ? env.name : env.envId;
}

// The label comparison is natural: a run of digits compares as the number it spells, so
// "KubeCoder-2" sorts before "KubeCoder-10".
const LABEL_ORDER = new Intl.Collator(undefined, { numeric: true });

// The order rows are listed in. A Map preserves insertion order, which is arrival order — the
// fetch's, then each frame's — so it is not an order at all; sorting on the label is what keeps a
// row where the operator last saw it across a re-render. Two envs whose labels compare equal —
// the same label, or "env-01" beside "env-1" — are separated by their ids, which are unique, so
// the order is total.
export function compareEnvironments(left: Environment, right: Environment): number {
  const byName = LABEL_ORDER.compare(displayName(left), displayName(right));
  if (byName !== 0) {
    return byName;
  }
  return left.envId < right.envId ? -1 : left.envId > right.envId ? 1 : 0;
}

export class FleetStore {
  private readonly environments = new Map<string, Environment>();
  // One env's sessions, as its last `sessions` frame carried them. An env with no entry is one no
  // frame has arrived for yet, which — the connect seed being one frame per env — is a state the
  // tree sees only between the fetch landing and the frames queued behind it draining (stream.ts).
  private readonly sessionSets = new Map<string, SessionView[]>();
  private readonly timerSet = new Map<string, Timer>();

  constructor(private readonly onChange: (change: FleetChange) => void) {}

  // The client's own fetch, adopted whole: it is the reconcile, so an env it does not carry is
  // one that left while this window was not listening. The session sets and the timers go with it
  // — the connection this seed belongs to re-sends every one of them, so a timer deleted while the
  // window was not listening is gone once the seed's frames have drained.
  //
  // `unprojectable` is the answer's second field: the env-ids whose record is present but did not
  // project this time, so `items` carries no state for them and their absence from it is not a
  // departure. One this window already holds survives the replacement exactly as it stands — the
  // read fault costs the row neither its place nor its session set, and the env's next `state` or
  // `sessions` frame replaces either whole. One this window holds no row for is skipped rather
  // than adopted: an id is not a projection, and there is nothing to draw a row from.
  //
  // The set rides with the row because the ground the general drop stands on does not hold for a
  // withheld env: the connect seed replays the sets the fleet hub holds, and a controller that
  // restarted during the fault seeded that hub from `list()` — which is what the fault takes the
  // env out of.
  seed(items: Environment[], unprojectable: readonly string[] = []): void {
    const heldEnvironments = new Map<string, Environment>();
    const heldSessions = new Map<string, SessionView[]>();
    for (const envId of unprojectable) {
      const held = this.environments.get(envId);
      if (held === undefined) {
        continue;
      }
      heldEnvironments.set(envId, held);
      const sessions = this.sessionSets.get(envId);
      if (sessions !== undefined) {
        heldSessions.set(envId, sessions);
      }
    }
    this.environments.clear();
    this.sessionSets.clear();
    this.timerSet.clear();
    for (const environment of items) {
      this.environments.set(environment.envId, environment);
    }
    for (const [envId, environment] of heldEnvironments) {
      this.environments.set(envId, environment);
    }
    for (const [envId, sessions] of heldSessions) {
      this.sessionSets.set(envId, sessions);
    }
    this.onChange({ kind: 'seeded' });
  }

  applyState(environment: Environment): void {
    this.environments.set(environment.envId, environment);
    this.onChange({ kind: 'state', envId: environment.envId });
  }

  // One env's session set, whole. Every env the controller knows carries one, an env with no
  // sessions included, so an absent entry says no frame has arrived rather than no sessions.
  applySessions(envId: string, sessions: SessionView[]): void {
    this.sessionSets.set(envId, sessions);
    this.onChange({ kind: 'sessions', envId });
  }

  applyGone(envId: string): void {
    this.environments.delete(envId);
    // An env's `gone` frame is the last word on its set too: nothing further arrives for it.
    this.sessionSets.delete(envId);
    this.onChange({ kind: 'gone', envId });
  }

  // One timer, whole.
  applyTimer(timer: Timer): void {
    this.timerSet.set(timer.timerId, timer);
    this.onChange({ kind: 'timer', timerId: timer.timerId });
  }

  // A timer created and deleted before this window drained reaches it as the `timer-gone` alone
  // (api/controller-api.md, the timer channel), so one for a timer the store does not hold moves
  // nothing.
  applyTimerGone(timerId: string): void {
    if (!this.timerSet.delete(timerId)) {
      return;
    }
    this.onChange({ kind: 'timer-gone', timerId });
  }

  // Drops the fleet. The view holds rows only while the credential is one the controller accepts:
  // VS Code renders a view's welcome contents only while it has NO children, so a tree still
  // holding the last fleet it saw would hide the first-run surface that says the credential is
  // gone or refused.
  clear(): void {
    this.environments.clear();
    this.sessionSets.clear();
    this.timerSet.clear();
    this.onChange({ kind: 'cleared' });
  }

  list(): Environment[] {
    return [...this.environments.values()].sort(compareEnvironments);
  }

  environment(envId: string): Environment | undefined {
    return this.environments.get(envId);
  }

  // What one env's session rows are built from, and what decides whether its row opens at all.
  sessions(envId: string): SessionView[] {
    return this.sessionSets.get(envId) || [];
  }

  timers(): Timer[] {
    return [...this.timerSet.values()].sort(compareTimers);
  }

  timer(timerId: string): Timer | undefined {
    return this.timerSet.get(timerId);
  }
}

// The parse boundary for a pushed frame. A declared type is not a check: the payload is whatever
// the socket delivered, and the store keys on `envId` or `timerId`, so that is what is established
// here.
function readKey(parsed: unknown, key: 'envId' | 'timerId'): string | undefined {
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    return undefined;
  }
  const value = (parsed as Record<string, unknown>)[key];
  return typeof value === 'string' && value !== '' ? value : undefined;
}

// applyFrame folds one frame into the store, and is where the fleet stream's seven kinds are
// decided between:
//
//   state        this env's projection, whole — replaces what the store holds for it
//   sessions     this env's session set, whole — replaces what the store holds for it
//   gone         the env left — removed, session set and all
//   timer        this timer, whole — replaces what the store holds for it
//   timer-gone   the timer was deleted — removed
//   notification DROPPED. v1 raises nothing on a state change or an agent message (R31): three
//                open windows would raise it three times, and Telegram is where notifications
//                still land.
//   enrollment   DROPPED, unread and UNLOGGED. Every subscriber is sent every announcement, and
//                the frame carries the `requestId` guarding the enrolling machine's
//                unauthenticated handoff — so a client that does not render the operator's
//                prompt, which this one does not, must not surface it or write it anywhere.
//
// The two dropped kinds return before the payload is parsed, so no log line this function can
// emit has ever seen one. Nothing else in the ladder echoes a payload either: a garbled frame is
// reported by kind alone.
export function applyFrame(store: FleetStore, frame: SseFrame): void {
  const timerFrame = frame.event === 'timer' || frame.event === 'timer-gone';
  if (
    !timerFrame &&
    frame.event !== 'state' &&
    frame.event !== 'gone' &&
    frame.event !== 'sessions'
  ) {
    return;
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(frame.data);
  } catch {
    console.warn('[kubecoder-desktop] ' + frame.event + ' frame dropped: invalid JSON');
    return;
  }
  if (timerFrame) {
    const timerId = readKey(parsed, 'timerId');
    if (timerId === undefined) {
      console.warn('[kubecoder-desktop] ' + frame.event + ' frame dropped: no timer id');
      return;
    }
    if (frame.event === 'timer') {
      store.applyTimer(parsed as Timer);
      return;
    }
    store.applyTimerGone(timerId);
    return;
  }
  const envId = readKey(parsed, 'envId');
  if (envId === undefined) {
    console.warn('[kubecoder-desktop] ' + frame.event + ' frame dropped: no env id');
    return;
  }
  if (frame.event === 'state') {
    store.applyState(parsed as Environment);
    return;
  }
  if (frame.event === 'sessions') {
    // `sessions` is optional on the wire: an env holding none carries the key not at all.
    store.applySessions(envId, (parsed as EnvironmentSessions).sessions || []);
    return;
  }
  store.applyGone(envId);
}
