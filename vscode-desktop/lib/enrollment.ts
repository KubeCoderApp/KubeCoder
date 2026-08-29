// Enrolling this machine (R35): the client half of the flow slice 187 shipped the server half of.
//
// A machine holding no credential cannot mint one — `POST /clients` is operator-guarded — so it
// posts an OPEN request naming itself, the controller parks it and announces it, and the operator
// approves it in Telegram after comparing the verification code this machine displays against the
// one the prompt carries. That comparison is what binds the credential to the machine in front of
// them, so the code is surfaced for as long as the flow waits.
//
// The four states the poll answers each have their own recovery, which is why the controller
// declares them separately (api/controller-api.md):
//
//   pending   nobody has answered yet — wait
//   approved  the credential, on this one response, burned as it is read
//   denied    the operator refused; the request stands until its TTL
//   gone      expired, already collected, or never held
//
// `gone` is one answer for several histories — including an approval that landed in the last
// seconds of the 300s TTL, which the controller does not extend (187's close-out, B4) — so it is
// START OVER here and never a denial. A denial is the one answer that says the operator said no.
//
// The wait is bounded by a poll COUNT rather than a clock, so an injected `sleep` makes the whole
// flow deterministic under test. The controller's own TTL is the real bound and expires first: the
// count below outlasts it, so what normally ends an unanswered flow is the controller's `gone`.
//
// `vscode`-free like the rest of lib/: the progress notification, the input box and the store are
// all the caller's.

import { failureCause } from './controller';
import type { ControllerOutcome } from './controller';
import type { ClientEnrollmentStatus, ClientEnrollmentTicket } from '../contracts/contracts';

// The gap between polls. The wait is on a human reading Telegram, not on a machine, so this is
// slow enough to cost the controller nothing over five minutes and quick enough that an approval
// is collected while the operator is still looking at the phone.
const POLL_INTERVAL_MS = 2000;

// 360s at the interval above, past the request's own 300s TTL — so a flow nobody answers ends on
// the controller's `gone` rather than here, and this bound only catches a controller that answers
// `pending` forever.
const MAX_POLLS = 180;

// The controller's rule for a client name (`POST /clients`): normalised to trimmed lowercase, at
// most 40 characters, matching `[a-z0-9][a-z0-9._-]*`. The controller VALIDATES it — a refusal is
// relayed like any other — and what is here is only the seed the operator is offered.
const NAME_MAX_LENGTH = 40;

export const ENROLLMENT_ASKING_MESSAGE = 'Asking the controller to enroll this machine…';

export const ENROLLMENT_NO_CREDENTIAL_REASON =
  'the controller approved the enrollment but handed back no credential';

export const ENROLLMENT_UNREADABLE_STATE_REASON =
  'the controller answered the enrollment poll with a state this version cannot read';

export const ENROLLMENT_TIMEOUT_REASON =
  'the enrollment request was still unanswered, and the wait was given up on';

// What the operator watches while the request is parked. It carries the verification code, which
// is the whole of what they compare in Telegram, and the name the controller parked the request
// under — which may differ from what was typed, since the controller normalises it.
export function enrollmentPrompt(ticket: ClientEnrollmentTicket): string {
  return (
    'Approve “' +
    ticket.name +
    '” in Telegram — verification code ' +
    ticket.verificationCode
  );
}

// A machine's hostname, shaped into something the controller's rule accepts, or nothing where
// there is no such shaping. It seeds the name box and the operator edits it freely; nothing here
// decides whether a name is acceptable, since the controller answers that.
export function suggestedClientName(hostname: string | undefined): string | undefined {
  if (typeof hostname !== 'string') {
    return undefined;
  }
  const shaped = hostname
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/^[^a-z0-9]+/, '')
    .slice(0, NAME_MAX_LENGTH);
  return shaped === '' ? undefined : shaped;
}

// How the flow ended. `cancelled` is silent at the call site: the operator ended the wait and
// knows what they did. `gone` carries no name — the controller answers none on that state, and
// there is nothing to say about a request that is no longer there beyond starting again.
export type EnrollmentResult =
  | { outcome: 'approved'; credential: string; name: string }
  | { outcome: 'denied'; name: string }
  | { outcome: 'gone' }
  | { outcome: 'cancelled' }
  | { outcome: 'failed'; reason: string };

export interface EnrollmentFlowOptions {
  // `POST /clients/enrollments`, and the `GET` behind every poll. Both are unauthenticated.
  park: () => Promise<ControllerOutcome<ClientEnrollmentTicket>>;
  poll: (requestId: string) => Promise<ControllerOutcome<ClientEnrollmentStatus>>;
  // The progress notification's line, rewritten as the flow moves. Once the request is parked it
  // holds the verification code, and it holds it until the flow ends.
  report: (message: string) => void;
  cancelled: () => boolean;
  sleep: (delayMs: number) => Promise<void>;
  pollIntervalMs?: number;
  maxPolls?: number;
}

// Park a request and wait it out. Every refusal either route can answer — a name the controller
// rejects, a name a static client already holds, a parked set that is full, a transport failure —
// comes back as one `failed` reason for the caller to report; nothing here decides what a status
// code means.
export async function runEnrollment(options: EnrollmentFlowOptions): Promise<EnrollmentResult> {
  const intervalMs =
    typeof options.pollIntervalMs === 'number' ? options.pollIntervalMs : POLL_INTERVAL_MS;
  const maxPolls = typeof options.maxPolls === 'number' ? options.maxPolls : MAX_POLLS;

  options.report(ENROLLMENT_ASKING_MESSAGE);
  const parked = await options.park();
  if (parked.outcome !== 'ok') {
    return { outcome: 'failed', reason: failureCause(parked) };
  }
  const ticket = parked.body;
  options.report(enrollmentPrompt(ticket));

  // The first poll is issued at once rather than after a gap: an operator who answers while the
  // notification is still drawing has their credential collected on the spot, and the approval's
  // window is whatever is left of the request's original TTL (B4).
  for (let polls = 0; ; polls += 1) {
    if (options.cancelled()) {
      return { outcome: 'cancelled' };
    }
    const answer = await options.poll(ticket.requestId);
    if (answer.outcome !== 'ok') {
      return { outcome: 'failed', reason: failureCause(answer) };
    }
    const status = answer.body;

    if (status.state === 'approved') {
      // The credential is on this one response and nowhere else, ever — so an approval that
      // arrives without one is a dead end rather than something to poll past: the next read of
      // the same request answers `gone`.
      const credential = status.credential;
      if (typeof credential !== 'string' || credential === '') {
        return { outcome: 'failed', reason: ENROLLMENT_NO_CREDENTIAL_REASON };
      }
      return { outcome: 'approved', credential, name: ticket.name };
    }
    if (status.state === 'denied') {
      return { outcome: 'denied', name: ticket.name };
    }
    if (status.state === 'gone') {
      return { outcome: 'gone' };
    }
    if (status.state !== 'pending') {
      return { outcome: 'failed', reason: ENROLLMENT_UNREADABLE_STATE_REASON };
    }

    if (polls >= maxPolls) {
      return { outcome: 'failed', reason: ENROLLMENT_TIMEOUT_REASON };
    }
    await options.sleep(intervalMs);
  }
}
