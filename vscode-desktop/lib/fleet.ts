// The fleet this window holds, and what a stream frame does to it.
//
// The store is the environment view's whole model: the client's own `GET /environments` seeds it
// and the stream's frames move it (R6). A `state` frame is a WHOLE replacement for one env and a
// `gone` frame is a removal — frames are unidentified, coalescing and never replayed, so there is
// no cursor to keep, nothing to de-duplicate and no edit to track. Every mutation re-renders the
// view from what the store holds.
//
// `vscode`-free, like everything else under lib/: the store signals a change through the callback
// its owner hands it, so it runs under `node --test` with no host.

import type { Environment } from '../contracts/contracts';
import type { SseFrame } from './sse';

// What moved, handed to the store's owner with every change. The environment view re-renders
// whole either way, but an env's sessions are NOT on the stream (sessions.ts): the id is the
// only signal the window gets that one env's session list may have moved, and `cleared` is the
// one change that must not send the window back to the controller — it is the credential going.
export type FleetChange =
  | { kind: 'seeded' }
  | { kind: 'cleared' }
  | { kind: 'state'; envId: string }
  | { kind: 'gone'; envId: string };

// The row's label: the env's name when it is set, else its env-id — the fleet-wide rule of
// record (`display_label_or`, bot/src/kubecoder_bot/render.py:188). Both `null` and the empty
// string are unset.
export function displayName(env: Environment): string {
  return typeof env.name === 'string' && env.name !== '' ? env.name : env.envId;
}

// The order rows are listed in. A Map preserves insertion order, which is arrival order — the
// fetch's, then each frame's — so it is not an order at all; sorting on the label is what keeps a
// row where the operator last saw it across a re-render. Two envs sharing a label are separated by
// their ids, which are unique, so the order is total.
function compareEnvironments(left: Environment, right: Environment): number {
  const byName = displayName(left).localeCompare(displayName(right));
  if (byName !== 0) {
    return byName;
  }
  return left.envId < right.envId ? -1 : left.envId > right.envId ? 1 : 0;
}

export class FleetStore {
  private readonly environments = new Map<string, Environment>();

  constructor(private readonly onChange: (change: FleetChange) => void) {}

  // The client's own fetch, adopted whole: it is the reconcile, so an env it does not carry is
  // one that left while this window was not listening.
  seed(items: Environment[]): void {
    this.environments.clear();
    for (const environment of items) {
      this.environments.set(environment.envId, environment);
    }
    this.onChange({ kind: 'seeded' });
  }

  applyState(environment: Environment): void {
    this.environments.set(environment.envId, environment);
    this.onChange({ kind: 'state', envId: environment.envId });
  }

  applyGone(envId: string): void {
    this.environments.delete(envId);
    this.onChange({ kind: 'gone', envId });
  }

  // Drops the fleet. The view holds rows only while the credential is one the controller accepts:
  // VS Code renders a view's welcome contents only while it has NO children, so a tree still
  // holding the last fleet it saw would hide the first-run surface that says the credential is
  // gone or refused.
  clear(): void {
    this.environments.clear();
    this.onChange({ kind: 'cleared' });
  }

  list(): Environment[] {
    return [...this.environments.values()].sort(compareEnvironments);
  }

  environment(envId: string): Environment | undefined {
    return this.environments.get(envId);
  }
}

// The parse boundary for a pushed frame. A declared type is not a check: the payload is whatever
// the socket delivered, and the store keys on `envId`, so that is what is established here.
function readEnvId(parsed: unknown): string | undefined {
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    return undefined;
  }
  const envId = (parsed as Record<string, unknown>).envId;
  return typeof envId === 'string' && envId !== '' ? envId : undefined;
}

// applyFrame folds one frame into the store, and is where the fleet stream's four kinds are
// decided between:
//
//   state        this env's projection, whole — replaces what the store holds for it
//   gone         the env left — removed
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
  if (frame.event !== 'state' && frame.event !== 'gone') {
    return;
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(frame.data);
  } catch {
    console.warn('[kubecoder-desktop] ' + frame.event + ' frame dropped: invalid JSON');
    return;
  }
  const envId = readEnvId(parsed);
  if (envId === undefined) {
    console.warn('[kubecoder-desktop] ' + frame.event + ' frame dropped: no env id');
    return;
  }
  if (frame.event === 'state') {
    store.applyState(parsed as Environment);
    return;
  }
  store.applyGone(envId);
}
