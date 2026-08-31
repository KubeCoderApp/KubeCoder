// An environment's children in the fleet tree — its sessions — and the fetch policy behind them.
//
// Sessions are NOT on the state stream, and no frame announces one either: the only session fact
// the env projection carries is `capabilities.claudeCode.sessionState`, derived from the boot
// `claude` session's tmux liveness alone (worker/internal/capability/claudecode.go), and an
// unchanged projection is published to nobody (controller fleet_stream.publish). A second
// interactive session, and every headless one, therefore move the wire not at all. So the only way
// this window learns a session list is to ask for it (`GET /environments/{envId}/sessions`), and
// there is no refresh button to press instead (R11), which leaves the cache's lifetime as the
// whole of the policy:
//
//   * a list is fetched when a row is expanded and nothing is held for that env;
//   * a held list is READ AGAIN every `REVALIDATE_MS` for as long as the row stays open and the
//     panel is visible. A panel that comes back kicks the loop, which reads at once where the loop
//     had exited and otherwise leaves the gap it is already sitting in to run out — so
//     `REVALIDATE_MS` is the bound on how long a session started or stopped anywhere else (the
//     TUI, the bot, another window) can stay off an open row, and it is the only bound there is;
//   * it is dropped when the row is COLLAPSED, so the next expansion asks again;
//   * it is dropped when that env's own projection moves, which is a NARROW signal — the boot
//     session's liveness and a status leaving `running`, and nothing else of the session set;
//   * it is dropped for every env when the fleet is re-seeded or cleared.
//
// Holding the rows between those moments is what keeps a whole-tree re-render — which every
// single frame fires — from re-asking the controller once per expanded env. A re-read that comes
// back with what is already held fires nothing, the way the controller suppresses a projection
// that re-derived unchanged.
//
// `vscode`-free like the rest of lib/: a row is data the entry point turns into a `TreeItem`.

import type { SessionListResponse, SessionState, SessionMode, SessionView } from '../contracts/contracts';
import type { ControllerOutcome } from './controller';
import { failureCause } from './controller';
import type { Confirmation } from './env-actions';
import { HARD_BREAK, codeSpan, escapeMarkdown } from './rows';
import type { RowIcon } from './rows';
import { SESSION_ROW_CONTEXT } from './views';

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

// The two tokens a session row's own buttons ride on (R24), matched by `sessionRowWhen` in
// views.ts the way the environment row's are. A notice row carries neither the kind nor a token,
// so it offers nothing by construction.
export const SESSION_ATTACH_TOKEN = 'attach';
export const SESSION_STOP_TOKEN = 'stopSession';

// What a session row offers. Stop is ungated — `DELETE …/sessions/{name}` is idempotent and
// removes the session and its slot whatever its liveness, so it is the verb that clears a stopped
// row too (the bot offers it on every session's detail for the same reason).
//
// The arrow is gated three ways, and each gate is a fact the button cannot work without: the tmux
// attach happens INSIDE the pod this window is attached to (R26), an `interactive` session is the
// only kind with a tmux to attach at all — the list is unified across both kinds — and a session
// that is not running has no client to join. `attached` is the window-authority resolution in
// lib/open.ts, which answers for this env alone and for no other row.
export function sessionContextValue(session: SessionView, attached: boolean): string {
  const tokens: string[] = [SESSION_ROW_CONTEXT, SESSION_STOP_TOKEN];
  if (attached && session.mode === 'interactive' && session.state === 'running') {
    tokens.push(SESSION_ATTACH_TOKEN);
  }
  return tokens.join(' ');
}

// The stop's modal copy, in the same facts the bot's `session_stop_confirm` states
// (bot/docs/ux/confirmations.md — the semantic reference, not a rendering one). The session is
// named by its `name` and not its title: the name is the handle the worker allocated and two
// sessions can carry one title, which is why the bot's own colliding rows fall back to it.
export function stopSessionConfirmation(session: SessionView): Confirmation {
  return {
    message: 'Stop session ' + session.name + '?',
    detail: 'This removes the session and its slot; it will not be restored.',
    affirmative: 'Stop',
  };
}

// A row in the launch-folder picker (R25/D104). Every row is a folder the start posts.
export interface LaunchFolderPick {
  label: string;
  cwd: string;
}

// The picker's rows: the candidates in the order the controller listed them (config-ordered,
// primary first — the only order that surface states), preceded by the environment's configured
// launch folder where that surface did not already list it.
//
// Each path is its own label VERBATIM: the route answers `/work`-relative display paths already,
// the D087 form the session rows render (api/controller-api.md,
// `GET /environments/{envId}/sessions/cwds`), and `configuredCwd` arrives from the same call in
// that same form — so nothing here re-renders one, nothing prefixes it, and the compare that
// decides whether to prepend is a plain string match within one response. The bot's picker leaves
// its candidates alone for the same reason.
export function launchFolderPicks(cwds: string[], configuredCwd: string): LaunchFolderPick[] {
  const candidates = cwds.map((cwd) => ({ label: cwd, cwd }));
  if (cwds.includes(configuredCwd)) {
    return candidates;
  }
  return [{ label: configuredCwd, cwd: configuredCwd }, ...candidates];
}

export type SessionLoad = (envId: string) => Promise<ControllerOutcome<SessionListResponse>>;

// How long a held list may stand before it is read again. Short enough that a session the operator
// started elsewhere is on the row by the time they look for it, long enough that an open row costs
// the controller four worker-proxied reads a minute and no more.
const REVALIDATE_MS = 15000;

export interface SessionStoreOptions {
  // One env's rows have moved: the tree re-renders and asks for them again. Only a revalidation
  // calls it — every other path here answers a render that is already under way.
  changed?: () => void;
  revalidateMs?: number;
  // The gap itself. The default is a cancellable timer; a test injects one it steps by hand, so
  // the loop's shape is asserted rather than raced.
  sleep?: (delayMs: number) => Promise<void>;
}

// The per-environment session cache the policy at the top of this file is written on.
export class SessionStore {
  private readonly rows = new Map<string, EnvChild[]>();
  private readonly reads = new Map<string, Promise<EnvChild[]>>();
  // Bumped by every drop. A read that started before one has answered a question that has since
  // been asked again, so its rows are handed to the render that asked and never cached.
  private readonly generations = new Map<string, number>();
  private readonly options: SessionStoreOptions;
  private readonly revalidateMs: number;
  // Whether the operator can see the panel at all. A hidden view is asked for nothing and shows
  // nothing, so revalidating one is a read no eye is on.
  private visible = false;
  private looping = false;
  private timer: NodeJS.Timeout | null = null;
  private wake: (() => void) | null = null;

  constructor(
    private readonly load: SessionLoad,
    options?: SessionStoreOptions
  ) {
    this.options = options || {};
    this.revalidateMs =
      typeof this.options.revalidateMs === 'number' ? this.options.revalidateMs : REVALIDATE_MS;
  }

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
      // A row that was just opened is a row to keep honest from here on.
      void this.revalidate(false);
      return rows;
    });
    this.reads.set(envId, read);
    return read;
  }

  // The panel's visibility, as the host reports it. Held lists survive the panel going away — the
  // operator's expansions do — and coming back kicks the loop, since nothing was revalidated while
  // it was hidden and what it holds is as old as the moment it went. Where the loop is still
  // sitting out the gap it entered before the hide, `looping` swallows the kick and the read lands
  // at that gap's end instead: the bound is `REVALIDATE_MS` either way.
  setVisible(visible: boolean): void {
    if (visible === this.visible) {
      return;
    }
    this.visible = visible;
    if (visible) {
      void this.revalidate(true);
    }
  }

  // Ends the loop now rather than at the end of a gap it is sitting out: a disposed window leaves
  // no timer behind. A window that is gone can see nothing, so the loop's own visibility check is
  // what stops it — there is no second flag to keep in step with this one.
  dispose(): void {
    this.visible = false;
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    const wake = this.wake;
    this.wake = null;
    if (wake) {
      wake();
    }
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

  // One revalidation loop at a time, for as long as there is an open row on a visible panel to
  // keep honest. `now` is the panel coming back: everything held is already as old as the time it
  // spent hidden, so that round runs before the first gap rather than after it — where a loop was
  // still running, `looping` returns instead and the running loop's own gap is the wait.
  private async revalidate(now: boolean): Promise<void> {
    if (this.looping) {
      return;
    }
    this.looping = true;
    try {
      let immediate = now;
      while (this.visible && this.rows.size > 0) {
        if (!immediate) {
          await this.pause();
          if (!this.visible) {
            return;
          }
        }
        immediate = false;
        await this.round();
      }
    } finally {
      this.looping = false;
    }
  }

  // Every held list, read again. A list that comes back what it was is left alone: the tree
  // re-renders whole, so firing on an answer nothing moved in would rebuild every row in the panel
  // four times a minute.
  private async round(): Promise<void> {
    for (const envId of [...this.rows.keys()]) {
      const generation = this.generation(envId);
      const outcome = await this.load(envId);
      // The panel went while this read was in flight — hidden, or the window with it: the answer
      // is nobody's, and the envs behind this one in the round are not asked for at all.
      if (!this.visible) {
        return;
      }
      // Collapsed, or its env's state moved, while the read was in flight. Caching the answer now
      // would put a list back under a row that dropped it.
      if (this.generation(envId) !== generation) {
        continue;
      }
      const rows = sessionRows(envId, outcome);
      if (JSON.stringify(rows) === JSON.stringify(this.rows.get(envId))) {
        continue;
      }
      this.rows.set(envId, rows);
      if (this.options.changed) {
        this.options.changed();
      }
    }
  }

  private pause(): Promise<void> {
    const sleep = this.options.sleep;
    return sleep ? sleep(this.revalidateMs) : this.wait(this.revalidateMs);
  }

  // Cancellable, like the stream's backoff: dispose() resolves it.
  private wait(delayMs: number): Promise<void> {
    return new Promise((resolve) => {
      this.wake = resolve;
      this.timer = setTimeout(() => {
        this.timer = null;
        this.wake = null;
        resolve();
      }, delayMs);
    });
  }
}
