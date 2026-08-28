// What an environment row OFFERS: which lifecycle verb its one slot carries, whether the Samba
// folder button is on it, and the copy each destructive verb confirms with. The row's presentation
// — label, icon, hover — is env-row.ts; this is the other half of the same row.
//
// Two rules shape it (R16):
//
//   * ONE lifecycle slot. Start, Stop, Kill and Retry share it and are visible, never in the
//     overflow. `error` is the one state that carries two of them, Retry and Kill, because the bot
//     offers both there (bot/docs/ux/button-rows.md) and an environment that errored with a pod
//     still up is exactly what Kill exists for.
//   * Retry is a LABEL, not a route. The controller has none: the bot's Retry posts `start`
//     (bot/src/kubecoder_bot/render.py `CB_START = "start"  # start:<envId> (also "retry" from
//     error)`), and so does this button.
//
// Which buttons a row shows is decided by the host, off the row's `contextValue` — a kind marker
// plus one token per offered verb, matched by the `when` clauses in views.ts. Both this file and
// the manifest read those tokens, which is why they are named here rather than spelled inline.
//
// `vscode`-free like the rest of lib/.

import type { EnvStatus, Environment } from '../contracts/contracts';
import { ENVIRONMENT_ROW_CONTEXT } from './views';

// The four verbs the one slot carries.
export type LifecycleVerb = 'start' | 'stop' | 'kill' | 'retry';

// The verbs that confirm before they run. Stop, Start, Retry and Rename do not: the first two are
// the ordinary path and cost nothing that is not recoverable, and a rename is metadata.
export type ConfirmedVerb = 'kill' | 'restart' | 'reset' | 'delete';

// The token a row carries when the Samba folder button is on it.
export const SAMBA_TOKEN = 'samba';

// The slot's contents per status. Every state but `deleting` offers something: `deleting` is on
// its way out and the slot renders inert rather than moving. The transitional states offer Kill —
// the operator-triggered zero-grace escape for a bring-up or a teardown that will not converge —
// because there is nothing else useful to offer mid-transition.
const LIFECYCLE_SLOT: Record<EnvStatus, LifecycleVerb[]> = {
  running: ['stop'],
  stopped: ['start'],
  error: ['retry', 'kill'],
  provisioning: ['kill'],
  starting: ['kill'],
  stopping: ['kill'],
  deleting: [],
};

export function lifecycleSlot(status: EnvStatus): LifecycleVerb[] {
  return LIFECYCLE_SLOT[status];
}

// The host serving the env's `/work` share, under the same three gates the hover's SMB line runs
// (env-row.ts, and the bot's card before it): the deployment-wide capability says the sidecar is
// COMPOSED, and the env being up with a populated DNS name sits on top of that rather than being
// folded into it. Undefined is "no share to open", which is what takes the button off the row.
export function sambaHost(env: Environment): string | undefined {
  if (!env.capabilities.samba.enabled) {
    return undefined;
  }
  if (env.status !== 'running' || !env.endpoints.dnsName) {
    return undefined;
  }
  return env.endpoints.dnsName;
}

// The share as the platform's file manager takes it (R39). Windows takes the UNC share as a
// `file:` URL — `file://<host>/work` IS `\\<host>\work` — and Linux's file managers take gvfs's
// and KIO's `smb:` scheme through the desktop's URL handler. The share is fixed at `/work` and
// carries no username: the share is authenticated and the client prompts for the account, so
// baking one in only makes the path wrong for everyone else.
//
// Neither form was exercised on a desktop (R44).
export function sambaUri(env: Environment, platform: string): string | undefined {
  const host = sambaHost(env);
  if (host === undefined) {
    return undefined;
  }
  return platform === 'win32' ? 'file://' + host + '/work' : 'smb://' + host + '/work';
}

// The row's `contextValue`: the kind marker every environment row carries, then one token per
// verb the row offers. The host matches it against the `when` clauses views.ts builds, so a token
// that is absent takes its button off the row — silently, with no disabled ghost button.
export function environmentContextValue(env: Environment): string {
  const tokens: string[] = [ENVIRONMENT_ROW_CONTEXT, ...lifecycleSlot(env.status)];
  if (sambaHost(env) !== undefined) {
    tokens.push(SAMBA_TOKEN);
  }
  return tokens.join(' ');
}

// A modal confirmation, as the host takes one: the headline, the body under it and the one label
// the extension authors (a modal draws its own Cancel).
export interface Confirmation {
  message: string;
  detail: string;
  affirmative: string;
}

// What each destructive verb costs, in the same facts the bot's confirmations state
// (bot/docs/ux/confirmations.md — the SEMANTIC reference, not a rendering one). Each names what
// THAT verb destroys, so the operator is never surprised; reset deliberately omits the shared-home
// line, because reset never touches the shared home and mentioning it would only add noise.
//
// The verb's own word is both the headline's and the affirmative's: a modal's other button is
// Cancel, drawn by the host, so the pair reads as the question and its answer.
const CONFIRMATIONS: Record<ConfirmedVerb, { word: string; detail: string }> = {
  kill: {
    word: 'Kill',
    detail:
      "The pod is force-removed at zero grace to recover a stuck environment. The environment's" +
      ' storage, its address and its DNS name are kept, and it can be started again.',
  },
  restart: {
    word: 'Restart',
    detail:
      'The pod is recreated against the on-disk configuration, so running sessions and' +
      ' tool-container state go with it. A configuration the controller refuses is reported' +
      ' without touching the running environment.',
  },
  reset: {
    word: 'Reset',
    detail:
      "This wipes the environment's storage — /work, the persistent home folders and the" +
      " services' data — then rebuilds it from the repository's manifest and brings it back up." +
      ' The environment keeps its id, its address and its DNS name.',
  },
  delete: {
    word: 'Delete',
    detail:
      "This removes the pod, the environment's storage, its load-balancer address and its .home" +
      ' DNS name. The shared home folder is kept.',
  },
};

export function confirmation(verb: ConfirmedVerb, label: string): Confirmation {
  const copy = CONFIRMATIONS[verb];
  return { message: copy.word + ' ' + label + '?', detail: copy.detail, affirmative: copy.word };
}
