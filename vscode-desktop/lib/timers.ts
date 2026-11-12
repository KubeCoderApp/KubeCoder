// A row of the timers view (R7): one per timer of every project, as the stream's timer channel
// pushed it. The store holding the timers is lib/fleet.ts — the connect seed re-sends every timer
// the way it re-sends every session set, so the two share the store's seed and clear — and this
// module is what one timer looks like as a row: its label, description, icon, verbs and hover.
//
// Every time a row shows reads in the timer's OWN zone — the `timezone` it echoes, the zone its
// cron is read in — and names no zone (the operator's ruling: the timezone is not surfaced), so a
// `0 3 * * *` timer reads 03:00. The bot's Timers screens render the same instants the same way
// (bot/src/kubecoder_bot/render.py, `_timer_time`), and its reason words are the ones below.
//
// `vscode`-free like the rest of lib/: a row is data the entry point turns into a `TreeItem`.

import type {
  Timer,
  TimerFailure,
  TimerFailureOutcome,
  TimerFailureReason,
} from '../contracts/contracts';
import type { Confirmation } from './env-actions';
import { HARD_BREAK, codeSpan, escapeMarkdown } from './rows';
import type { RowIcon } from './rows';
import { TIMER_ROW_CONTEXT } from './views';

// The row's verb tokens (lib/views.ts builds the manifest's clauses out of the same names).
export const TIMER_RUN_TOKEN = 'run';
export const TIMER_DELETE_TOKEN = 'delete';

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

// An instant's wall-clock fields in one zone. Numeric parts only: a locale's month abbreviations
// differ across ICU versions (en-GB's September reads `Sept` on a newer one), so the month's name
// is this module's own.
interface WallClock {
  year: number;
  month: number;
  day: number;
  hour: number;
  minute: number;
}

function formatterFor(zone: string): Intl.DateTimeFormat {
  const options: Intl.DateTimeFormatOptions = {
    year: 'numeric',
    month: 'numeric',
    day: 'numeric',
    hour: 'numeric',
    minute: 'numeric',
    hourCycle: 'h23',
  };
  try {
    return new Intl.DateTimeFormat('en-US', { ...options, timeZone: zone });
  } catch {
    // A zone the controller resolved and this host's time-zone data does not carry — the
    // constructor's RangeError. It reads UTC, as `kc timer list` does for a zone it cannot load.
    return new Intl.DateTimeFormat('en-US', { ...options, timeZone: 'UTC' });
  }
}

function wallClock(ms: number, formatter: Intl.DateTimeFormat): WallClock {
  const parts: Record<string, number> = {};
  for (const part of formatter.formatToParts(ms)) {
    parts[part.type] = Number(part.value);
  }
  return {
    year: parts.year,
    month: parts.month,
    day: parts.day,
    hour: parts.hour,
    minute: parts.minute,
  };
}

// One instant off the wire, in `zone`: the time alone on the day `now` falls on there, its date as
// well on any other day, and the year only when it is not `now`'s — `03:00`, `20 Sep 03:00`,
// `20 Sep 2027 03:00`. A value that is no instant at all is rendered verbatim rather than thrown
// out of the row.
export function timerTime(value: string, zone: string, now: number): string {
  const ms = Date.parse(value);
  if (!Number.isFinite(ms)) {
    return value;
  }
  const formatter = formatterFor(zone);
  const at = wallClock(ms, formatter);
  const today = wallClock(now, formatter);
  const pad = (part: number): string => String(part).padStart(2, '0');
  const clock = pad(at.hour) + ':' + pad(at.minute);
  if (at.year === today.year && at.month === today.month && at.day === today.day) {
    return clock;
  }
  let date = at.day + ' ' + MONTHS[at.month - 1];
  if (at.year !== today.year) {
    date += ' ' + at.year;
  }
  return date + ' ' + clock;
}

// The longest wait the timers view's day watch arms at once. The clock its timers run on can stop
// while the machine sleeps, so each firing re-reads the wall clock rather than trusting one wait to
// last until the day changes.
export const TIMERS_DAY_CHECK_MS = 60 * 1000;

const TWO_DAYS_MS = 2 * 24 * 60 * 60 * 1000;

// The first instant after `now` at which some timer's zone is on a day `now` is not there — when a
// time a row shows as today's stops being today's. None for no timers. A day change is a step the
// date takes forward, so a bisection between `now` and two days on finds it to the millisecond:
// midnight, or the jump that skips it.
export function timersDayChange(timers: Timer[], now: number): number | undefined {
  let soonest: number | undefined;
  for (const zone of new Set(timers.map((timer) => timer.timezone))) {
    const formatter = formatterFor(zone);
    const today = wallClock(now, formatter);
    const isToday = (at: number): boolean => {
      const clock = wallClock(at, formatter);
      return clock.year === today.year && clock.month === today.month && clock.day === today.day;
    };
    let before = now;
    let after = now + TWO_DAYS_MS;
    while (after - before > 1) {
      const middle = Math.floor((before + after) / 2);
      if (isToday(middle)) {
        before = middle;
      } else {
        after = middle;
      }
    }
    soonest = soonest === undefined ? after : Math.min(soonest, after);
  }
  return soonest;
}

// When the timer next runs. A one-off's pending retry reads as its number and when it is due, in
// the bot's words: while `retryAt` is set, `failedRuns` is that retry's number.
export function timerNext(timer: Timer, now: number): string {
  if (typeof timer.retryAt === 'string') {
    return 'retry ' + timer.failedRuns + ' at ' + timerTime(timer.retryAt, timer.timezone, now);
  }
  return typeof timer.nextRunAt === 'string'
    ? timerTime(timer.nextRunAt, timer.timezone, now)
    : 'no next run';
}

// A run waiting for an environment slot, in the timer's zone; `queuedUntil` is set only while it
// waits.
function queuedLine(timer: Timer, now: number): string | undefined {
  const running = timer.running;
  if (running === null || running === undefined || typeof running.queuedUntil !== 'string') {
    return undefined;
  }
  const until = timerTime(running.queuedUntil, timer.timezone, now);
  return 'Queued until ' + until + ' — waiting for an environment slot';
}

// The error state on the row, and in the hover: the bot's words for both.
const IN_ERROR = 'in error';
const IN_ERROR_LINE = 'In error. Its retries are used up: it runs again only on Run Now.';

// The row's description, beside the title: the project, because two projects can hold a timer
// titled alike, and when it next runs — `in error` for a one-off in the error state, which has no
// next run — or, while its run waits for a slot, until when it waits.
export function timerDescription(timer: Timer, now: number): string {
  const queued = queuedLine(timer, now);
  if (queued !== undefined) {
    return timer.repo + ' · ' + queued;
  }
  return timer.repo + ' · ' + (timer.inError ? IN_ERROR : timerNext(timer, now));
}

// The failure record, where it is the more recent of the timer's two — by when each run started,
// a timer's runs never overlapping. Compared as instants: the wire's offsets need not agree.
export function latestFailure(timer: Timer): TimerFailure | undefined {
  const failure = timer.lastFailure;
  if (failure === null || failure === undefined) {
    return undefined;
  }
  const success = timer.lastSuccess;
  if (success !== null && success !== undefined) {
    if (Date.parse(failure.startedAt) <= Date.parse(success.startedAt)) {
      return undefined;
    }
  }
  return failure;
}

// A run in flight spins, whatever the records say; then a one-off in the error state wears an icon
// no last failure does; otherwise the more recent record decides — a skip is a warning, a failure
// an error, and a success or a timer never run reads as the clock. The spinner takes the blue the
// environment rows' in-motion statuses wear (env-row.ts).
const FAILURE_ICONS: Record<TimerFailureOutcome, RowIcon> = {
  skipped: { icon: 'warning', color: 'charts.yellow' },
  failed: { icon: 'error', color: 'charts.red' },
};

export function timerIcon(timer: Timer): RowIcon {
  if (timer.running !== null && timer.running !== undefined) {
    return { icon: 'sync~spin', color: 'charts.blue' };
  }
  if (timer.inError) {
    return { icon: 'circle-slash', color: 'charts.red' };
  }
  const failure = latestFailure(timer);
  if (failure !== undefined) {
    return FAILURE_ICONS[failure.outcome];
  }
  return { icon: 'clock', color: 'icon.foreground' };
}

// The row's kind marker and its verbs. Delete is on every row; Run now is absent while a run is in
// flight, which the controller refuses with a `409` — a verb the timer cannot take is not offered
// (D232's rule for the environment rows).
export function timerContextValue(timer: Timer): string {
  const tokens = [TIMER_ROW_CONTEXT];
  if (timer.running === null || timer.running === undefined) {
    tokens.push(TIMER_RUN_TOKEN);
  }
  tokens.push(TIMER_DELETE_TOKEN);
  return tokens.join(' ');
}

// Each reason's words, the bot's own for all nine (bot/src/kubecoder_bot/render.py). A skip's
// name no environment — the judged lines under them do; a failure's name the environment the run
// reached where the record carries one, and a `controller-restarted` or `controller-error` record
// can carry no `envId`.
type ReasonWords = string | { reached: (env: string) => string; unreached: string };

const REASON_WORDS: Record<TimerFailureReason, ReasonWords> = {
  'in-use': 'every environment was in use',
  'no-environment': 'the project has no environment a run may take',
  'no-capacity': 'no capacity to start an environment',
  start: { reached: (env) => 'could not start ' + env, unreached: 'could not start an environment' },
  'worker-unreachable': {
    reached: (env) => 'could not reach the worker in ' + env,
    unreached: 'could not reach the worker',
  },
  timeout: { reached: (env) => 'timed out in ' + env, unreached: 'timed out' },
  'turn-error': {
    reached: (env) => 'the turn ended in an error in ' + env,
    unreached: 'the turn ended in an error',
  },
  'controller-restarted': {
    reached: (env) => 'lost to a controller restart in ' + env,
    unreached: 'lost to a controller restart',
  },
  'controller-error': {
    reached: (env) => 'the controller hit an unexpected error in ' + env,
    unreached: 'the controller hit an unexpected error',
  },
};

// A failure record's reason in words, as Markdown, naming an environment by its label — `labelFor`
// answers the fleet's label for an env-id. This extension updates itself on its own clock, so it
// can meet a controller that records a reason newer than this table: that one reads as its slug.
export function timerReason(failure: TimerFailure, labelFor: (envId: string) => string): string {
  const words: ReasonWords | undefined = REASON_WORDS[failure.reason];
  if (words === undefined) {
    return escapeMarkdown(failure.reason);
  }
  if (typeof words === 'string') {
    return words;
  }
  if (typeof failure.envId !== 'string') {
    return words.unreached;
  }
  return words.reached(escapeMarkdown(labelFor(failure.envId)));
}

// ` in <env>` for a record that reached an environment, and nothing for one that did not.
function where(envId: string | null | undefined, labelFor: (envId: string) => string): string {
  return typeof envId === 'string' ? ' in ' + escapeMarkdown(labelFor(envId)) : '';
}

// The row's hover: what the row does not say, in the bot's detail order — the schedule, the next
// run, the error state, the run in flight, then the last success and the last failure kept apart
// (the operator's ruling: split like Jenkins), the failure with its outcome, its reason and every
// environment the run judged and could not use. No zone is named, and no length budget applies: a
// hover has no ceiling, where the bot's clamps exist for Telegram's.
//
// Built out of wire text — the title, the cron, a judged environment's detail — so the string is
// never flagged `supportThemeIcons` (docs/environment-rows.md).
export function timerTooltip(
  timer: Timer,
  labelFor: (envId: string) => string,
  now: number
): string {
  const zone = timer.timezone;
  // Exactly one of `at` and `cron` is set (api/controller-api.md, the `Timer` resource).
  const schedule =
    typeof timer.cron === 'string'
      ? 'cron ' + codeSpan(timer.cron)
      : 'at ' + timerTime(timer.at as string, zone, now);
  const lines = [
    '**' + escapeMarkdown(timer.title) + '** · ' + escapeMarkdown(timer.repo),
    'Schedule: ' + schedule,
    'Next run: ' + timerNext(timer, now),
  ];
  if (timer.inError) {
    lines.push(IN_ERROR_LINE);
  }
  const running = timer.running;
  const queued = queuedLine(timer, now);
  if (queued !== undefined) {
    lines.push(queued);
  } else if (running !== null && running !== undefined) {
    lines.push(
      'Running since ' + timerTime(running.startedAt, zone, now) + where(running.envId, labelFor)
    );
  }
  const success = timer.lastSuccess;
  lines.push(
    success === null || success === undefined
      ? 'Last success: never'
      : 'Last success: ' + timerTime(success.startedAt, zone, now) + where(success.envId, labelFor)
  );
  const failure = timer.lastFailure;
  if (failure === null || failure === undefined) {
    lines.push('Last failure: never');
    return lines.join(HARD_BREAK);
  }
  const judged = failure.judged || [];
  lines.push(
    'Last failure: ' +
      timerTime(failure.startedAt, zone, now) +
      ' — ' +
      failure.outcome +
      ': ' +
      timerReason(failure, labelFor) +
      (judged.length > 0 ? ':' : '')
  );
  for (const environment of judged) {
    lines.push(
      '• ' + escapeMarkdown(labelFor(environment.envId)) + ': ' + escapeMarkdown(environment.detail)
    );
  }
  return lines.join(HARD_BREAK);
}

// The order rows are listed in: by title, then by project, then by id — so a row stays where the
// operator last saw it across a re-render, as the environment rows do (lib/fleet.ts). An order by
// next run would move a cron timer's row every time it ran.
export function compareTimers(left: Timer, right: Timer): number {
  const byTitle = left.title.localeCompare(right.title);
  if (byTitle !== 0) {
    return byTitle;
  }
  const byRepo = left.repo.localeCompare(right.repo);
  if (byRepo !== 0) {
    return byRepo;
  }
  return left.timerId < right.timerId ? -1 : left.timerId > right.timerId ? 1 : 0;
}

// Delete's modal, in the facts the bot's confirmation states: the timer by its title and its
// project, and that it runs no more.
export function deleteTimerConfirmation(timer: Timer): Confirmation {
  return {
    message: 'Delete timer ' + timer.title + ' · ' + timer.repo + '?',
    detail: "It runs no more, and it can't be restored.",
    affirmative: 'Delete',
  };
}
