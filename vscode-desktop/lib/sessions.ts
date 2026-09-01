// An environment's children in the fleet tree — its Claude Code sessions — as the stream pushes
// them.
//
// The set rides its own `sessions` frame, whole and latest-wins per env, and the controller seeds
// one frame per environment on connect, empty sets included (api/controller-api.md). So a session
// created, ended or reaped anywhere — the `kc` TUI, the bot, the MCP adapter, another window —
// reaches these rows when its frame lands, and there is nothing here to fetch, cache, revalidate
// or drop: `FleetStore` holds the set and the tree renders it.
//
// `vscode`-free like the rest of lib/: a row is data the entry point turns into a `TreeItem`.

import type { SessionState, SessionMode, SessionView } from '../contracts/contracts';
import type { Confirmation } from './env-actions';
import { HARD_BREAK, codeSpan, escapeMarkdown } from './rows';
import type { RowIcon } from './rows';
import { SESSION_ROW_CONTEXT } from './views';

// One session under its environment. `lingering` says the environment is not running, so this row
// is the last set its worker reported rather than a live one (api/controller-api.md): the frame
// carrying it is never cleared on shutdown, and the only way to be rid of the row is to start the
// environment and end the session.
export interface SessionRow {
  kind: 'session';
  envId: string;
  session: SessionView;
  lingering: boolean;
}

// The scheme of a muted session row's synthetic `resourceUri`, the sibling of the environment
// rows' (env-row.ts). It addresses no file and nothing opens it: the FileDecorationProvider needs
// a resource to key a row's label colour on, and the scheme is what tells this extension's rows
// from every other resource in the workbench.
export const SESSION_ROW_SCHEME = 'kubecoder-session';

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

// A session row's id. Env-ids are DNS-label-safe (D027), so a colon cannot occur in one and no id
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

// A lingering row's `state` is the last thing its worker said before the environment left
// `running`, so the row takes the stopped tint whatever that state reads — it names nothing that
// is running now.
export function sessionIcon(row: SessionRow): RowIcon {
  return SESSION_ICONS[row.lingering ? 'stopped' : row.session.state];
}

// The row a decoration provider mutes, addressed. A row carries this URI IFF it is muted, and the
// decoration behind the scheme never varies — together that is what keeps the host's per-URI
// decoration cache honest across a re-render, since a row that stops being muted loses the URI
// rather than keeping one whose decoration would have to change under it.
//
// Two rows are muted, and both read as secondary beside a live interactive one: a headless
// session, which is a driven engine session no operator is sitting in front of (R3), and every
// row under an environment that is not running, which carries no verbs either.
export function sessionRowResourceUri(row: SessionRow): string | undefined {
  if (!row.lingering && row.session.mode !== 'headless') {
    return undefined;
  }
  return SESSION_ROW_SCHEME + ':/' + sessionRowId(row.envId, row.session.name);
}

// The session's hover: what the row's label and its cwd do not say. The title is free text lifted
// out of a Claude transcript and the cwd is the worker's own path, so both are escaped — and the
// string carries no `$(…)` of its own, since the entry point may not flag a hover built out of
// wire text `supportThemeIcons` (rows.ts). A lingering row's state is qualified as last known:
// the icon beside it already says stopped, and the word is the worker's last report, not a claim
// about now.
export function sessionTooltip(row: SessionRow, nowMs: number): string {
  const session = row.session;
  const state = STATE_WORDS[session.state] + (row.lingering ? ' (last known)' : '');
  return [
    '**' + escapeMarkdown(session.title) + '**',
    codeSpan(session.name) + ' · ' + state + ' · ' + MODE_WORDS[session.mode],
    codeSpan(session.cwd),
    'Last activity: ' + escapeMarkdown(relativeAge(session.lastActivityAt, nowMs)),
  ].join(HARD_BREAK);
}

// One env's children, from the set its last frame carried. The interactive rows lead, in the order
// the worker listed them — the bot's rule too, and the only order either surface states — and the
// headless ones follow as a block behind them, in that same order (R3). An env with no sessions
// has no children, and the expander the tree then leaves off is what says so (R4).
export function sessionRows(
  envId: string,
  sessions: SessionView[],
  lingering: boolean
): SessionRow[] {
  const rows: SessionRow[] = sessions.map((session) => ({
    kind: 'session',
    envId,
    session,
    lingering,
  }));
  return [
    ...rows.filter((row) => row.session.mode === 'interactive'),
    ...rows.filter((row) => row.session.mode !== 'interactive'),
  ];
}

// The two tokens a session row's own buttons ride on (R24), matched by `sessionRowWhen` in
// views.ts the way the environment row's are.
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
//
// A lingering row offers neither: the kind marker alone leaves it with no button at all, since
// every session row's menu entry is gated on one of the two tokens (package.json). The gate is the
// ENVIRONMENT's status and not the worker's reachability — a running environment whose worker has
// gone keeps live rows, and an action that does not go through reports the controller's refusal.
export function sessionContextValue(row: SessionRow, attached: boolean): string {
  if (row.lingering) {
    return SESSION_ROW_CONTEXT;
  }
  const session = row.session;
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
