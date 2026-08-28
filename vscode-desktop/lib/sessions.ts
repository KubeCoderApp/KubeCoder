// An environment's children in the fleet tree — its sessions — and the fetch policy behind them.
//
// Sessions are NOT on the state stream: a frame carries the env projection and nothing else, so
// the only way this window learns a session list is to ask for it
// (`GET /environments/{envId}/sessions`). There is no refresh button to press instead (R11), so
// the cache is where the policy is written:
//
//   * a list is fetched when a row is expanded and nothing is held for that env;
//   * it is dropped when the row is COLLAPSED, so the next expansion asks again;
//   * it is dropped when that env's own state moves — starting or stopping a session moves
//     `capabilities.claudeCode.sessionState` on the env projection, which IS pushed — and the
//     re-render that follows re-asks for a row that is still open;
//   * it is dropped for every env when the fleet is re-seeded or cleared.
//
// Holding the rows between those moments is what keeps a whole-tree re-render — which every
// single frame fires — from re-asking the controller once per expanded env.
//
// `vscode`-free like the rest of lib/: a row is data the entry point turns into a `TreeItem`.

import type { SessionListResponse, SessionState, SessionMode, SessionView } from '../contracts/contracts';
import type { ControllerOutcome } from './controller';
import { failureCause } from './controller';
import { HARD_BREAK, codeSpan, escapeMarkdown } from './rows';
import type { RowIcon } from './rows';

// One session under its environment.
export interface SessionRow {
  kind: 'session';
  envId: string;
  session: SessionView;
}

// What an expanded environment shows when it has no sessions, or when the list could not be read
// — a row rather than a popup: the operator opened this node, so the answer belongs in it (R31
// leaves out notification delivery, not the reply to an action the operator took).
export interface NoticeRow {
  kind: 'notice';
  id: string;
  label: string;
  description?: string;
  icon: RowIcon;
}

export type EnvChild = SessionRow | NoticeRow;

// R24: the sparkle the in-pod extension gives a session's terminal panel
// (vscode-extension/extension.ts), so one session reads as one thing across the two extensions.
// A stopped session keeps the icon and loses the colour, as a stopped env row does.
const SESSION_ICONS: Record<SessionState, RowIcon> = {
  running: { icon: 'sparkle', color: 'charts.green' },
  stopped: { icon: 'sparkle', color: 'disabledForeground' },
};

const STATE_WORDS: Record<SessionState, string> = {
  running: 'Running',
  stopped: 'Stopped',
};

// The kind discriminator, spelled for the operator. `headless` is a driven, queue-less engine
// session and `interactive` a tmux-backed Claude one; the list route is unified across both.
const MODE_WORDS: Record<SessionMode, string> = {
  interactive: 'Interactive',
  headless: 'Headless',
};

// A child row's id. Env-ids are DNS-label-safe (D027), so a colon cannot occur in one and no id
// composed here can collide with the bare env-id an environment row carries (env-row.ts) — which
// is what keeps the host's selection and expansion state straight across a re-render.
export function sessionRowId(envId: string, name: string): string {
  return envId + '::' + name;
}

// Render a recorded absolute cwd in the operator-facing relative-under-`/work` form (D087):
// `/work/DesignAssistant` → `DesignAssistant`, `/work/a/b` → `a/b`; `/work` itself, a bare
// `/work/` and any non-`/work` path render verbatim. The trailing slash on the prefix is
// load-bearing — it is what keeps `/workshop` from reading as a child of `/work`. Display-only:
// nothing here is stored, matched or sent. Mirrors the worker's `workpath.Display` and the bot's
// `_display_cwd`, degenerate-case guard included.
export function displayCwd(cwd: string): string {
  const prefix = '/work/';
  if (cwd.startsWith(prefix)) {
    const rest = cwd.slice(prefix.length);
    if (rest !== '') {
      return rest;
    }
  }
  return cwd;
}

// A coarse single-unit age: the largest unit that fits, with correct singular and plural and no
// "ago" suffix; "just now" under a minute and for a timestamp ahead of the clock. `now` is the
// caller's so the result is deterministic. A value the runtime cannot read as a date renders
// verbatim rather than as `NaN` — the same degrade the bot's formatters take.
export function relativeAge(at: string, nowMs: number): string {
  const then = Date.parse(at);
  if (Number.isNaN(then)) {
    return at;
  }
  const minutes = Math.floor((nowMs - then) / 60000);
  if (minutes < 1) {
    return 'just now';
  }
  if (minutes < 60) {
    return minutes + (minutes === 1 ? ' minute' : ' minutes');
  }
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    return hours + (hours === 1 ? ' hour' : ' hours');
  }
  const days = Math.floor(hours / 24);
  return days + (days === 1 ? ' day' : ' days');
}

export function sessionIcon(session: SessionView): RowIcon {
  return SESSION_ICONS[session.state];
}

// The session's hover: what the row's label and its cwd do not say. The title is free text lifted
// out of a Claude transcript and the cwd is the worker's own path, so both are escaped — and the
// string carries no `$(…)` of its own, since the entry point may not flag a hover built out of
// wire text `supportThemeIcons` (rows.ts).
export function sessionTooltip(session: SessionView, nowMs: number): string {
  return [
    '**' + escapeMarkdown(session.title) + '**',
    codeSpan(session.name) +
      ' · ' +
      STATE_WORDS[session.state] +
      ' · ' +
      MODE_WORDS[session.mode],
    codeSpan(session.cwd),
    'Last activity: ' + escapeMarkdown(relativeAge(session.lastActivityAt, nowMs)),
  ].join(HARD_BREAK);
}

// One env's children, from the answer that was asked for. The sessions are kept in the order the
// worker listed them — the bot's rule too, and the only order either surface states.
export function sessionRows(
  envId: string,
  outcome: ControllerOutcome<SessionListResponse>
): EnvChild[] {
  if (outcome.outcome !== 'ok') {
    return [
      {
        kind: 'notice',
        id: sessionRowId(envId, 'unavailable'),
        label: 'Sessions unavailable',
        description: failureCause(outcome),
        icon: { icon: 'warning', color: 'charts.yellow' },
      },
    ];
  }
  const sessions = outcome.body.sessions || [];
  if (sessions.length === 0) {
    return [
      {
        kind: 'notice',
        id: sessionRowId(envId, 'empty'),
        label: 'No sessions',
        icon: { icon: 'info', color: 'descriptionForeground' },
      },
    ];
  }
  return sessions.map((session) => ({ kind: 'session', envId, session }) as SessionRow);
}

export type SessionLoad = (envId: string) => Promise<ControllerOutcome<SessionListResponse>>;

// The per-environment session cache the policy at the top of this file is written on.
export class SessionStore {
  private readonly rows = new Map<string, EnvChild[]>();
  private readonly reads = new Map<string, Promise<EnvChild[]>>();
  // Bumped by every drop. A read that started before one has answered a question that has since
  // been asked again, so its rows are handed to the render that asked and never cached.
  private readonly generations = new Map<string, number>();

  constructor(private readonly load: SessionLoad) {}

  // What the tree shows under one environment. Held rows come back synchronously — the host asks
  // for them again on every re-render, and a promise per fold would put a spinner under a row
  // whose sessions have not moved.
  children(envId: string): EnvChild[] | Promise<EnvChild[]> {
    const held = this.rows.get(envId);
    if (held !== undefined) {
      return held;
    }
    const reading = this.reads.get(envId);
    if (reading !== undefined) {
      return reading;
    }
    const generation = this.generation(envId);
    const read = this.load(envId).then((outcome) => {
      const rows = sessionRows(envId, outcome);
      if (this.generation(envId) !== generation) {
        return rows;
      }
      this.reads.delete(envId);
      this.rows.set(envId, rows);
      return rows;
    });
    this.reads.set(envId, read);
    return read;
  }

  forget(envId: string): void {
    this.rows.delete(envId);
    this.reads.delete(envId);
    this.generations.set(envId, this.generation(envId) + 1);
  }

  clear(): void {
    for (const envId of new Set([...this.rows.keys(), ...this.reads.keys()])) {
      this.forget(envId);
    }
  }

  private generation(envId: string): number {
    return this.generations.get(envId) || 0;
  }
}
