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
import type { OpenTransport } from './open';
import { ENVIRONMENT_ROW_CONTEXT } from './views';

// The four verbs the one slot carries.
export type LifecycleVerb = 'start' | 'stop' | 'kill' | 'retry';

// The four verbs that live in the row's context menu rather than its button strip — reached by
// right-click (or Shift+F10) and by nothing else, since the host draws row buttons for the
// `inline` group alone.
export type ContextMenuVerb = 'restart' | 'reset' | 'delete' | 'rename';

// The verbs that confirm before they run. Stop, Start, Retry and Rename do not: the first two are
// the ordinary path and cost nothing that is not recoverable, and a rename is metadata.
export type ConfirmedVerb = 'kill' | 'restart' | 'reset' | 'delete';

// The token a row carries when the Samba folder button is on it.
export const SAMBA_TOKEN = 'samba';

// The token the create-session sparkle rides on (R16). It is on a RUNNING row and no other: every
// route in the worker-proxied family runs one gate and answers `409 conflict` at any other status
// (api/controller-api.md, "Worker-proxied families"), so the button would have nothing to do — the
// same fact that decides which rows carry a twistie at all (extension.ts).
export const CREATE_SESSION_TOKEN = 'createSession';

// The four tokens the open pairs ride on: per transport, the arrow that opens the environment in
// THIS window and the window-with-plus that opens it in a new one. Word characters throughout, so
// views.ts's `\b` boundaries match a whole token and never a piece of a longer one.
export const SSH_OPEN_TOKEN = 'sshHere';
export const SSH_OPEN_NEW_TOKEN = 'sshNew';
export const TUNNEL_OPEN_TOKEN = 'tunnelHere';
export const TUNNEL_OPEN_NEW_TOKEN = 'tunnelNew';

// The token that stands in for `start` while a start the operator pressed waits on the controller:
// its button is a spinner, so the press shows it is in hand and cannot be made twice. Only `start`
// gives way to it — a status that moves under the press changes the slot as it always does.
export const START_PENDING_TOKEN = 'startPending';

export type OpenToken =
  | typeof SSH_OPEN_TOKEN
  | typeof SSH_OPEN_NEW_TOKEN
  | typeof TUNNEL_OPEN_TOKEN
  | typeof TUNNEL_OPEN_NEW_TOKEN;

// Every token an environment row's `contextValue` can carry after its kind marker: one per verb.
export type RowToken =
  | OpenToken
  | LifecycleVerb
  | typeof START_PENDING_TOKEN
  | typeof CREATE_SESSION_TOKEN
  | typeof SAMBA_TOKEN
  | ContextMenuVerb;

// What a row may offer beyond its status: R19's two visibility settings as they stand, and the
// transport this window is attached to THIS environment over (R22), where it is attached to it at
// all.
export interface OpenActions {
  ssh: boolean;
  tunnel: boolean;
  attachedOver?: OpenTransport;
}

// Which open buttons a row carries. A pair is present iff the environment is RUNNING, iff the
// deployment COMPOSES that transport — `capabilities.sshd.enabled` and
// `capabilities.codeTunnel.enabled` mirror the controller's own config, so they are identical on
// every environment in a snapshot and a pair appears and disappears fleet-wide — and iff its
// setting is on. Its absence is silent: no disabled ghost button, no explanatory row.
//
// `running` is the whole of the status gate — the footing create-session and the Samba folder are
// already on. It is not a claim that every other status is a row without a pod: an environment
// that errored may still have one up, which is exactly what Kill exists for above. It is that
// `running` is the only status this extension offers to open a window on.
//
// The WHOLE pair comes off where this window is already attached to this environment over that
// same transport: the arrow opens the folder the window already holds, and the new-window button
// only focuses the window that is already there. The OTHER transport's pair stays — it reaches the
// same environment on a different authority, which is neither.
//
// Transport LIVENESS gates nothing here. `sshd.state` and `codeTunnel.state` are what the buttons
// act on — a down sshd gives a press that says so, a tunnel that is not `active` gives a press
// that starts one — because hiding a button on a transport that is merely down would make the row
// flicker as environments come and go.
export function openTokens(env: Environment, open: OpenActions): OpenToken[] {
  if (env.status !== 'running') {
    return [];
  }
  const tokens: OpenToken[] = [];
  if (open.ssh && env.capabilities.sshd.enabled && open.attachedOver !== 'ssh') {
    tokens.push(SSH_OPEN_TOKEN, SSH_OPEN_NEW_TOKEN);
  }
  if (open.tunnel && env.capabilities.codeTunnel.enabled && open.attachedOver !== 'tunnel') {
    tokens.push(TUNNEL_OPEN_TOKEN, TUNNEL_OPEN_NEW_TOKEN);
  }
  return tokens;
}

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

// The four verbs the row's context menu carries, gated by status verb for verb the way the bot's
// own env-detail keyboards are (bot/docs/ux/button-rows.md, `_detail_buttons` in
// bot/src/kubecoder_bot/render.py): Restart on `running`, Reset on `stopped`, Delete on every
// status but `stopping`, Rename on every status but `deleting`. Parity with the bot is the rule:
// a verb the fleet's other surface does not offer at a status is not offered here either, so a
// press the controller would refuse is off the menu rather than relayed back as a `409`.
const CONTEXT_MENU: Record<EnvStatus, ContextMenuVerb[]> = {
  running: ['restart', 'delete', 'rename'],
  stopped: ['reset', 'delete', 'rename'],
  error: ['delete', 'rename'],
  provisioning: ['delete', 'rename'],
  starting: ['delete', 'rename'],
  stopping: ['rename'],
  deleting: ['delete'],
};

export function contextMenuVerbs(status: EnvStatus): ContextMenuVerb[] {
  return CONTEXT_MENU[status];
}

// The host serving the env's `/work` share, under the same three gates the bot's card runs for
// its SMB line: the deployment-wide capability says the sidecar is COMPOSED, and the env being up
// with a populated DNS name sits on top of that rather than being folded into it. Undefined is
// "no share to open", which is what takes the button off the row.
export function sambaHost(env: Environment): string | undefined {
  if (!env.capabilities.samba.enabled) {
    return undefined;
  }
  if (env.status !== 'running' || !env.endpoints.dnsName) {
    return undefined;
  }
  return env.endpoints.dnsName;
}

// How the share opens: the URL the desktop's own opener takes, and — on Windows — the UNC path
// the probe checks and the copy-path button writes. Off Windows there is no UNC path, and nothing
// probes.
export interface SambaTarget {
  url: string;
  uncPath?: string;
}

// The share as the platform's file manager takes it (R39). Windows takes the UNC share as a
// `file:` URL — `file://<host>/work` IS `\\<host>\work` — with the UNC path itself beside it for
// the probe that runs first (#808); Linux's file managers take gvfs's and KIO's `smb:` scheme.
// Both go to the desktop's URL handler. The share is fixed at `/work` and carries no username: the
// share is authenticated and the client prompts for the account, so baking one in only makes the
// path wrong for everyone else.
export function sambaTarget(env: Environment, platform: string): SambaTarget | undefined {
  const host = sambaHost(env);
  if (host === undefined) {
    return undefined;
  }
  return platform === 'win32'
    ? { url: 'file://' + host + '/work', uncPath: '\\\\' + host + '\\work' }
    : { url: 'smb://' + host + '/work' };
}

// The Windows probe's two bounds (#808). A share that answers promptly opens with nothing on
// screen, so the notice is drawn only once the wait is longer than a moment; the ceiling ends a
// wait nobody is watching. The operator's floor for the ceiling was thirty seconds: an
// unauthenticated share sits unanswered for a long time before Windows says so.
export const SHARE_PROBE_NOTICE_MS = 2000;
export const SHARE_PROBE_CEILING_MS = 60000;

// The one label the copy-path message carries, and the answer that means it was pressed.
export const COPY_SHARE_PATH = 'Copy path';

// What the probe of the UNC path came to. The probe classifies on the command's exit code alone
// and nothing is classified beyond reachable-or-not: which exit means "reachable but not
// authenticated" is not established here, so every failure gets the same instructions.
export type ShareProbe =
  | { outcome: 'reachable' }
  | { outcome: 'failed' }
  | { outcome: 'timed-out' }
  | { outcome: 'cancelled' };

// What the press does once the probe has answered: open the share, or open nothing and leave the
// operator the path to paste into Explorer's address bar. The copy-path button is on the message
// wherever it instructs, so the path never has to be retyped.
export type ShareAccess = { action: 'open' } | { action: 'instruct'; message: string };

export function shareAccess(uncPath: string, probe: ShareProbe): ShareAccess {
  switch (probe.outcome) {
    case 'reachable':
      return { action: 'open' };
    case 'cancelled':
      return instruct('stopped waiting for ' + uncPath + ' — it was still connecting');
    case 'timed-out':
      return instruct(
        'could not reach ' + uncPath + ' — no answer within ' + SHARE_PROBE_CEILING_MS / 1000 +
          ' seconds'
      );
    case 'failed':
      return instruct('could not reach ' + uncPath);
  }
}

function instruct(what: string): ShareAccess {
  return {
    action: 'instruct',
    message: 'KubeCoder: ' + what + '. Open Explorer and paste the path into its address bar.',
  };
}

// One token per verb the row offers, in the order the row carries them: the inline slots left to
// right, then the context menu (vscode-desktop/docs/row-actions.md). The row's `contextValue` is
// built from these, and so is the "Open environment…" pick's second step (lib/env-pick.ts).
// `startPending` is whether a start this window sent for the environment is still unanswered.
export function environmentRowTokens(
  env: Environment,
  open: OpenActions,
  startPending: boolean
): RowToken[] {
  const slot = lifecycleSlot(env.status).map((verb) =>
    verb === 'start' && startPending ? START_PENDING_TOKEN : verb
  );
  const tokens: RowToken[] = [...openTokens(env, open), ...slot];
  if (env.status === 'running') {
    tokens.push(CREATE_SESSION_TOKEN);
  }
  if (sambaHost(env) !== undefined) {
    tokens.push(SAMBA_TOKEN);
  }
  tokens.push(...contextMenuVerbs(env.status));
  return tokens;
}

// The row's `contextValue`: the kind marker every environment row carries, then its tokens. The
// host matches it against the `when` clauses views.ts builds, so a token that is absent takes its
// button off the row — silently, with no disabled ghost button.
export function environmentContextValue(
  env: Environment,
  open: OpenActions,
  startPending: boolean
): string {
  return [ENVIRONMENT_ROW_CONTEXT, ...environmentRowTokens(env, open, startPending)].join(' ');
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
