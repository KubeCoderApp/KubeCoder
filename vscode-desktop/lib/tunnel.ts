// Starting the code tunnel behind a press on one of its two open buttons (R20).
//
// The row shows nothing of this. Both pairs read as "open this environment here / in a new
// window", and the whole asymmetry between them lives here: where the SSH pair goes straight to
// the redirect, the tunnel pair first brings the tunnel up. `POST /environments/{envId}/tunnel`
// answers a tunnel status, and this flow waits the transient states out — `starting` polls
// `GET …/tunnel`, `login_required` surfaces the device login and goes on polling — until the
// tunnel is `active` and the open route will answer with a deep link instead of its bare `404`.
//
// The device login is ONE login across the whole fleet, ever (D042): the tunnel identity is
// shared between every environment, so what is surfaced here is not this environment's enrolment
// and the copy says so.
//
// Nothing here ever stops a tunnel — there is no stop-tunnel control (R20), matching the bot — so
// a cancelled flow leaves a tunnel that came up standing. The operator cancelled the wait.
//
// The wait is bounded by a poll COUNT rather than by a clock, so an injected `sleep` makes the
// whole flow deterministic under test rather than raced against one.
//
// `vscode`-free like the rest of lib/: the progress notification, the message and the browser are
// all the caller's, injected.

import { failureCause } from './controller';
import type { ControllerOutcome } from './controller';
import type { TunnelStatus } from '../contracts/contracts';

// The gap between polls. This polls the CONTROLLER for the worker's own view of a tunnel it is
// bringing up locally — not GitHub, whose device-flow interval the worker owns — so it is short
// enough that a tunnel coming up in a couple of seconds is opened in a couple of seconds.
const POLL_INTERVAL_MS = 1000;

// The bound on an unattended window: five minutes at the interval above, which a device login
// done by hand fits inside. Past it the flow says it gave up rather than holding a progress
// notification open for the life of the window. The notification is cancellable throughout, so
// this is never the bound on the operator's patience — only on their absence.
const MAX_POLLS = 300;

// What the progress notification says at each step. The operator reads these while the tunnel
// comes up, so they name what is being waited for and never the mechanism.
export const TUNNEL_STARTING_MESSAGE = 'Starting the code tunnel…';
export const TUNNEL_WAITING_MESSAGE = 'Waiting for the tunnel to come up…';
export const TUNNEL_SIGN_IN_MESSAGE = 'Waiting for the GitHub sign-in…';

// The sign-in line once the code is known. The information message that announces the login
// self-dismisses after a few seconds; the progress notification is the one surface that stays
// up for the whole wait, so it is where the operator finds the code again after the browser.
export function signInMessage(login: DeviceLogin): string {
  return (
    TUNNEL_SIGN_IN_MESSAGE + ' Enter code ' + login.userCode + ' at ' + login.verificationUri
  );
}

// `inactive` is a settled state, not a step on the way to one: the worker reports it when the
// tunnel process failed to spawn or exited (worker/internal/capability/codetunnel.go), so a start
// that lands back on it did not take. Every answer that is not one of the contract's four states
// lands here too, since none of them is one the flow can wait out.
const TUNNEL_NOT_UP_REASON = 'the tunnel did not come up';

const TUNNEL_TIMEOUT_REASON = 'the tunnel was still not up, and the wait was given up on';

// The GitHub device login, as a `login_required` status carries it. `expiresAt` is optional on the
// wire and stays optional here.
export interface DeviceLogin {
  verificationUri: string;
  userCode: string;
  expiresAt?: string;
}

// The login off a status, or nothing where the worker has not parsed the two fields out of the
// tunnel's own output yet. There is nothing to show without both — a code with no page to enter
// it at is not a login the operator can complete — and the flow goes on polling for the status
// that carries them.
export function deviceLogin(status: TunnelStatus): DeviceLogin | undefined {
  const verificationUri = status.verificationUri;
  const userCode = status.userCode;
  if (typeof verificationUri !== 'string' || verificationUri === '') {
    return undefined;
  }
  if (typeof userCode !== 'string' || userCode === '') {
    return undefined;
  }
  const login: DeviceLogin = { verificationUri, userCode };
  if (typeof status.expiresAt === 'string' && status.expiresAt !== '') {
    login.expiresAt = status.expiresAt;
  }
  return login;
}

// How long the code is still good for, in the coarse form the message carries — or nothing for an
// absent expiry, one the runtime cannot read as a date, and one already past, none of which is
// worth a sentence. `now` is the caller's, so the result is deterministic.
export function expiresIn(expiresAt: string | undefined, nowMs: number): string | undefined {
  if (expiresAt === undefined) {
    return undefined;
  }
  const at = Date.parse(expiresAt);
  if (Number.isNaN(at) || at <= nowMs) {
    return undefined;
  }
  const minutes = Math.floor((at - nowMs) / 60000);
  if (minutes < 1) {
    return 'less than a minute';
  }
  return minutes + (minutes === 1 ? ' minute' : ' minutes');
}

// What the operator is told when the tunnel asks for a device login. It carries the code and the
// page, because those two are the whole of what they have to do — and it says the sign-in is the
// fleet's rather than this environment's, since it happens once ever (D042) and a message that
// read as an enrolment of the environment they just pressed would invite one per environment.
//
// The environment is deliberately not named for the same reason.
export function deviceLoginMessage(login: DeviceLogin, nowMs: number): string {
  const expiry = expiresIn(login.expiresAt, nowMs);
  return (
    'KubeCoder: the code tunnel needs a GitHub sign-in — one for the whole fleet, not for this' +
    ' environment. Enter the code ' +
    login.userCode +
    ' at ' +
    login.verificationUri +
    '.' +
    (expiry === undefined ? '' : ' The code expires in ' + expiry + '.')
  );
}

// How the flow ended. `cancelled` is silent at the call site: the operator cancelled the wait and
// already knows.
export type TunnelFlowResult =
  | { outcome: 'active' }
  | { outcome: 'cancelled' }
  | { outcome: 'failed'; reason: string };

export interface TunnelFlowOptions {
  // `POST /environments/{envId}/tunnel`, and the `GET` behind every poll.
  start: () => Promise<ControllerOutcome<TunnelStatus>>;
  poll: () => Promise<ControllerOutcome<TunnelStatus>>;
  // The progress notification's line, rewritten as the flow moves.
  report: (message: string) => void;
  // The device login, handed over once per code.
  signIn: (login: DeviceLogin) => void;
  cancelled: () => boolean;
  sleep: (delayMs: number) => Promise<void>;
  pollIntervalMs?: number;
  maxPolls?: number;
}

// Bring the tunnel up, or say why it is not up. Every refusal the two routes can answer — a
// credential the controller turned down, an environment that is not running, a deployment that
// composes no tunnel, a transport failure — comes back as one `failed` reason for the caller to
// report; nothing here decides what a status code means.
export async function startTunnelFlow(options: TunnelFlowOptions): Promise<TunnelFlowResult> {
  const intervalMs =
    typeof options.pollIntervalMs === 'number' ? options.pollIntervalMs : POLL_INTERVAL_MS;
  const maxPolls = typeof options.maxPolls === 'number' ? options.maxPolls : MAX_POLLS;

  options.report(TUNNEL_STARTING_MESSAGE);
  const started = await options.start();
  if (started.outcome !== 'ok') {
    return { outcome: 'failed', reason: failureCause(started) };
  }

  let status = started.body;
  // The code already handed over. `login_required` repeats on every poll until the operator
  // signs in, and a second notification per poll is noise; a code that CHANGED is a new login —
  // the last one expired — and is surfaced again.
  let announced: string | undefined;

  // Only the two states the contract declares TRANSIENT are waited on. `active` is what the press
  // was after; everything else — `inactive`, and any answer that carries no state the contract
  // declares — is a tunnel that is not up, and waiting on one is waiting on nothing.
  for (let polls = 0; ; polls += 1) {
    if (status.state === 'active') {
      return { outcome: 'active' };
    }
    if (status.state === 'starting') {
      options.report(TUNNEL_WAITING_MESSAGE);
    } else if (status.state === 'login_required') {
      const login = deviceLogin(status);
      if (login !== undefined && login.userCode !== announced) {
        announced = login.userCode;
        options.signIn(login);
      }
      options.report(login === undefined ? TUNNEL_SIGN_IN_MESSAGE : signInMessage(login));
    } else {
      return { outcome: 'failed', reason: TUNNEL_NOT_UP_REASON };
    }

    if (options.cancelled()) {
      return { outcome: 'cancelled' };
    }
    if (polls >= maxPolls) {
      return { outcome: 'failed', reason: TUNNEL_TIMEOUT_REASON };
    }
    await options.sleep(intervalMs);
    if (options.cancelled()) {
      return { outcome: 'cancelled' };
    }
    const answer = await options.poll();
    if (answer.outcome !== 'ok') {
      return { outcome: 'failed', reason: failureCause(answer) };
    }
    status = answer.body;
  }
}
