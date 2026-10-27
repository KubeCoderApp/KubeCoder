// The "Open environment…" pick: every environment the window holds, the ones the environment
// view's default list hides included, and then the verbs the picked one's row offers.
//
// The first step lists the fleet under three separators — running, stopped, managed, in that
// order — each group in the natural order the view's rows are drawn in. A managed environment is
// in the managed group whatever its status; stopped is an environment of the operator's own that
// is `stopped`; running is every other one, `error` and the transitional states included. That is
// why each item carries its status as its description, which a tree row does not (R13).
//
// The second step is the picked environment's row verbs, read off the same tokens its row's
// `contextValue` is built from (lib/env-actions.ts) and named by the command each one's button or
// menu entry runs — so the pick offers what the row offers at that status, and nothing else
// (D232).
//
// `vscode`-free like the rest of lib/: a separator is described here, and extension.ts gives it
// the host's kind.

import type { Environment } from '../contracts/contracts';
import {
  CREATE_SESSION_TOKEN,
  SAMBA_TOKEN,
  SSH_OPEN_NEW_TOKEN,
  SSH_OPEN_TOKEN,
  START_PENDING_TOKEN,
  TUNNEL_OPEN_NEW_TOKEN,
  TUNNEL_OPEN_TOKEN,
  environmentRowTokens,
} from './env-actions';
import type { OpenActions, RowToken } from './env-actions';
import { managingClient } from './env-list';
import { compareEnvironments, displayName } from './fleet';
import {
  CREATE_SESSION_COMMAND_ID,
  DELETE_ENVIRONMENT_COMMAND_ID,
  KILL_ENVIRONMENT_COMMAND_ID,
  OPEN_ENVIRONMENT_FILES_COMMAND_ID,
  OPEN_ENVIRONMENT_SSH_COMMAND_ID,
  OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
  RENAME_ENVIRONMENT_COMMAND_ID,
  RESET_ENVIRONMENT_COMMAND_ID,
  RESTART_ENVIRONMENT_COMMAND_ID,
  RETRY_ENVIRONMENT_COMMAND_ID,
  START_ENVIRONMENT_COMMAND_ID,
  STOP_ENVIRONMENT_COMMAND_ID,
} from './views';

export type EnvironmentGroup = 'running' | 'stopped' | 'managed';

const GROUP_ORDER: EnvironmentGroup[] = ['running', 'stopped', 'managed'];

export function environmentGroup(env: Environment): EnvironmentGroup {
  if (managingClient(env) !== undefined) {
    return 'managed';
  }
  return env.status === 'stopped' ? 'stopped' : 'running';
}

// One entry of the first step: a group's separator, or an environment under it.
export type EnvironmentPick =
  | { kind: 'separator'; label: EnvironmentGroup }
  | { kind: 'environment'; label: string; description: string; environment: Environment };

// The first step's entries. A group holding no environment draws no separator.
export function environmentPicks(fleet: Environment[]): EnvironmentPick[] {
  const ordered = [...fleet].sort(compareEnvironments);
  const picks: EnvironmentPick[] = [];
  for (const group of GROUP_ORDER) {
    const members = ordered.filter((env) => environmentGroup(env) === group);
    if (members.length === 0) {
      continue;
    }
    picks.push({ kind: 'separator', label: group });
    for (const env of members) {
      picks.push({
        kind: 'environment',
        label: displayName(env),
        description: env.status,
        environment: env,
      });
    }
  }
  return picks;
}

// One entry of the second step: the command the row's button or menu entry runs, and the title
// package.json gives that command, which is what the row's tooltip or menu reads.
export interface RowVerb {
  command: string;
  label: string;
}

// The spinner a pending start shows is no verb, so the pick offers nothing in its place.
const ROW_VERBS: Record<Exclude<RowToken, typeof START_PENDING_TOKEN>, RowVerb> = {
  [SSH_OPEN_TOKEN]: { command: OPEN_ENVIRONMENT_SSH_COMMAND_ID, label: 'Open over SSH' },
  [SSH_OPEN_NEW_TOKEN]: {
    command: OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
    label: 'Open over SSH in a New Window',
  },
  [TUNNEL_OPEN_TOKEN]: {
    command: OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID,
    label: 'Open over the Tunnel',
  },
  [TUNNEL_OPEN_NEW_TOKEN]: {
    command: OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
    label: 'Open over the Tunnel in a New Window',
  },
  start: { command: START_ENVIRONMENT_COMMAND_ID, label: 'Start Environment' },
  stop: { command: STOP_ENVIRONMENT_COMMAND_ID, label: 'Stop Environment' },
  kill: { command: KILL_ENVIRONMENT_COMMAND_ID, label: 'Kill Environment' },
  retry: { command: RETRY_ENVIRONMENT_COMMAND_ID, label: 'Retry Environment' },
  [CREATE_SESSION_TOKEN]: { command: CREATE_SESSION_COMMAND_ID, label: 'Create Session' },
  [SAMBA_TOKEN]: { command: OPEN_ENVIRONMENT_FILES_COMMAND_ID, label: 'Open Files over SMB' },
  restart: { command: RESTART_ENVIRONMENT_COMMAND_ID, label: 'Restart' },
  reset: { command: RESET_ENVIRONMENT_COMMAND_ID, label: 'Reset' },
  delete: { command: DELETE_ENVIRONMENT_COMMAND_ID, label: 'Delete' },
  rename: { command: RENAME_ENVIRONMENT_COMMAND_ID, label: 'Rename' },
};

// The second step's entries, in the order the row carries its verbs. `open` and `startPending` are
// what the row would be rendered with: the settings, this window's attachment and its own start
// presses as they stand.
export function rowVerbs(env: Environment, open: OpenActions, startPending: boolean): RowVerb[] {
  const verbs: RowVerb[] = [];
  for (const token of environmentRowTokens(env, open, startPending)) {
    if (token !== START_PENDING_TOKEN) {
      verbs.push(ROW_VERBS[token]);
    }
  }
  return verbs;
}
