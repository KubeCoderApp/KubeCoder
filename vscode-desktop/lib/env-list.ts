// Which environments the environment view lists, and what its header says about them.
//
// The view has two lists and shows one at a time. It opens on the DEFAULT list: every environment
// but the cleanly stopped and the cleanly managed — the ones that need nothing of the operator.
// The eye in the view's title swaps the same view to the HIDDEN list, which holds exactly what the
// default list leaves out, and a Back arrow swaps it back. Which list is shown is held by the
// window alone and persisted nowhere, so every window opens on the default list.
//
// `vscode`-free like the rest of lib/: the attachment comes in as a predicate, and what comes out
// is the rows, the header's title and description, and the value the welcome contents are gated on.

import type { Environment } from '../contracts/contracts';

// The client that manages the environment — the name of the client principal that created it as
// managed — or undefined for one that is the operator's own. A controller older than the field
// carries none, which reads as the operator's own.
export function managingClient(env: Environment): string | undefined {
  return typeof env.managedBy === 'string' && env.managedBy !== '' ? env.managedBy : undefined;
}

function untroubled(env: Environment): boolean {
  return env.mode === 'normal' && (env.issues || []).length === 0;
}

// The bot's Stopped-list predicate (`_cleanly_stopped`, bot/src/kubecoder_bot/render.py): stopped,
// in normal mode and carrying no issue, warning or error alike.
export function cleanlyStopped(env: Environment): boolean {
  return env.status === 'stopped' && untroubled(env);
}

// Its analogue for a managed environment: one a client tends, in any status but `error`, in normal
// mode and carrying no issue. A managed environment in error, in recovery or carrying an issue is
// the operator's problem whoever manages it, so it is not hidden.
export function cleanlyManaged(env: Environment): boolean {
  return managingClient(env) !== undefined && env.status !== 'error' && untroubled(env);
}

// Whether starting an environment the hidden list holds takes it out of that list: a start moves it
// off `stopped`, which is all that hid one of the operator's own, while a managed one stays hidden
// in any status but `error`.
export function startLeavesHiddenList(env: Environment): boolean {
  return managingClient(env) === undefined;
}

// The view's title over each list. The default list's is the view's `name` in package.json, which
// is what the host draws until the title is first set.
export const DEFAULT_LIST_TITLE = 'Environments';
export const HIDDEN_LIST_TITLE = 'Environments - hidden';

// The marks the default list's description counts what it hides by: `7◻ 3☍` is seven cleanly
// stopped environments and three cleanly managed ones.
export const STOPPED_MARK = '◻';
export const MANAGED_MARK = '☍';

// What the empty default list's welcome contents are gated on (package.json `viewsWelcome`):
// `unloaded` while the window holds no fleet it has read — the welcome claims nothing of a fleet
// still being fetched — and then whether the default list hides anything, which is what decides
// whether the welcome offers the way into the hidden list.
export type HiddenEnvironments = 'unloaded' | 'none' | 'some';

export interface EnvironmentListInput {
  // The fleet the window holds, in the order the rows are drawn in.
  fleet: Environment[];
  // Whether that fleet is one the window has read since it last held none.
  loaded: boolean;
  // Whether the view is showing the hidden list rather than the default one.
  hiddenShown: boolean;
  // Whether this window is attached to the environment.
  attached: (envId: string) => boolean;
}

export interface EnvironmentList {
  // The rows the view shows, in the fleet's order.
  rows: Environment[];
  title: string;
  // The dimmed text the header draws after the title, or undefined for none.
  description: string | undefined;
  hiddenEnvironments: HiddenEnvironments;
}

// The list the view shows. The environment this window is attached to is always in the default
// list, whatever its state, and so never in the hidden one.
//
// The default list's description counts what it hides by kind — `7◻ 3☍` — leaving out a kind it
// hides none of, and is absent when it hides nothing. A managed environment counts as managed
// whatever its status, so a stopped managed one is counted once, under managed. The hidden list
// carries none: the count sits in the header beside the eye that opens that list, and the hidden
// list shows Back there instead.
export function environmentList(input: EnvironmentListInput): EnvironmentList {
  const shown: Environment[] = [];
  const hidden: Environment[] = [];
  let stopped = 0;
  let managed = 0;
  for (const env of input.fleet) {
    if (input.attached(env.envId) || !(cleanlyStopped(env) || cleanlyManaged(env))) {
      shown.push(env);
      continue;
    }
    hidden.push(env);
    if (managingClient(env) === undefined) {
      stopped += 1;
    } else {
      managed += 1;
    }
  }

  const hiddenEnvironments: HiddenEnvironments = !input.loaded
    ? 'unloaded'
    : hidden.length > 0
      ? 'some'
      : 'none';
  if (input.hiddenShown) {
    return { rows: hidden, title: HIDDEN_LIST_TITLE, description: undefined, hiddenEnvironments };
  }
  const counts: string[] = [];
  if (stopped > 0) {
    counts.push(stopped + STOPPED_MARK);
  }
  if (managed > 0) {
    counts.push(managed + MANAGED_MARK);
  }
  return {
    rows: shown,
    title: DEFAULT_LIST_TITLE,
    description: counts.length > 0 ? counts.join(' ') : undefined,
    hiddenEnvironments,
  };
}
