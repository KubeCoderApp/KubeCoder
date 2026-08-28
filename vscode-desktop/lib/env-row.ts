// What one environment row shows beyond its label: the status icon, the hover, and the resource
// identity a decoration hangs off. The label itself is `displayName` (fleet.ts), and the row
// carries no `description` — the icon and the hover are what say everything else (R13).
//
// The hover is the bot's env-detail card (bot/docs/ux/env-card.md) read as a SEMANTIC reference:
// the same facts under the same gates, in the same order. Two deliberate departures:
//
//   * no SSH line — Triage #709 took it off the bot's card, and the operator applied that here;
//   * no length budgets anywhere — every clamp and cap on the bot exists for Telegram's
//     ~4096-char message limit, and a hover has no such ceiling.
//
// Headlamp is the third: the bot renders `logsUrl` only inside its setup-failed block, and here
// it is a card fact of its own, rendered iff the snapshot carries the link (R14).
//
// The hover carries no `$(…)` glyph and the entry point does not flag it `supportThemeIcons`:
// that flag iconifies every `$(name)` in the value, and the value is built out of wire text a
// code span cannot escape — a backslash inside a code span is a backslash, so a setup command's
// `echo $(date)` would reach the operator as `echo ` and a glyph. Severity and status are carried
// by their words instead.
//
// `vscode`-free like the rest of lib/: the icon and its colour are ids the entry point turns into
// a `ThemeIcon`/`ThemeColor`, and the hover is Markdown source it wraps in a `MarkdownString`.

import type {
  EnvIssue,
  EnvStatus,
  Environment,
  IssueSeverity,
  SetupStatus,
} from '../contracts/contracts';
import { sambaHost } from './env-actions';
import { displayName } from './fleet';
import { HARD_BREAK, codeBlock, codeSpan, escapeMarkdown, linkTarget } from './rows';
import type { RowIcon } from './rows';

// The scheme of a row's synthetic `resourceUri`. It addresses no file and nothing opens it: it
// exists so the FileDecorationProvider has a resource to key the attached-environment marker on,
// the mechanism git tints Explorer rows with (R15). A provider is called for every resource in
// the workbench, so the scheme is what tells this extension's rows from everything else's.
export const ENV_ROW_SCHEME = 'kubecoder-env';

// Env-ids are DNS-label-safe (D027, controller/src/kubecoder_controller/naming.py), so the id
// needs no escaping to sit in a URI path — and the decoration provider recovers it by taking the
// leading slash back off.
export function environmentResourceUri(envId: string): string {
  return ENV_ROW_SCHEME + ':/' + envId;
}

const STATUS_ICONS: Record<EnvStatus, RowIcon> = {
  provisioning: { icon: 'tools', color: 'charts.blue' },
  running: { icon: 'vm-running', color: 'charts.green' },
  stopping: { icon: 'stop-circle', color: 'charts.blue' },
  stopped: { icon: 'vm-outline', color: 'disabledForeground' },
  starting: { icon: 'play-circle', color: 'charts.blue' },
  deleting: { icon: 'trash', color: 'charts.blue' },
  error: { icon: 'error', color: 'charts.red' },
};

const ISSUE_WORDS: Record<IssueSeverity, string> = {
  error: 'Error',
  warning: 'Warning',
};

const STATUS_WORDS: Record<EnvStatus, string> = {
  provisioning: 'Provisioning',
  running: 'Running',
  stopping: 'Stopping…',
  stopped: 'Stopped',
  starting: 'Starting…',
  deleting: 'Deleting…',
  error: 'Error',
};

// The word the recovery rider carries, after the status word and before the reason
// (bot/src/kubecoder_bot/render.py `_RECOVERY_WORD`). Recovery is the env's own declared mode, so
// it rides the header rather than displacing the status icon.
const RECOVERY_WORD = 'Recovery mode';

// The icon for a status alone. The capacity view's per-env rows reach it through here — a
// `CapacityEnvironment` carries a status and no issues channel — so the two views never draw one
// env with two different icons.
export function statusRowIcon(status: EnvStatus): RowIcon {
  return STATUS_ICONS[status];
}

// The icon a row shows — a function of the status AND the issues channel, not the status alone
// (`_env_icon`, bot/src/kubecoder_bot/render.py:998): a running env carrying a warning takes the
// warning icon its hover's `Warning:` line leads with, so the row cannot read healthy while the
// hover reports a problem. Every other status keeps its own icon.
export function statusIcon(env: Environment): RowIcon {
  const warned = (env.issues || []).some((issue) => issue.severity === 'warning');
  if (env.status === 'running' && warned) {
    return { icon: 'warning', color: 'charts.yellow' };
  }
  return statusRowIcon(env.status);
}

// An issue's recorded time in the bot's `YYYY-MM-DD HH:MM UTC` form, converted to UTC — so the
// suffix is true whatever offset arrived on the wire.
function issueTime(value: string): string {
  const at = new Date(value);
  const pad = (part: number): string => String(part).padStart(2, '0');
  return (
    at.getUTCFullYear() +
    '-' +
    pad(at.getUTCMonth() + 1) +
    '-' +
    pad(at.getUTCDate()) +
    ' ' +
    pad(at.getUTCHours()) +
    ':' +
    pad(at.getUTCMinutes()) +
    ' UTC'
  );
}

// One issue, whole: the severity leads in bold, so an entry is scannable at a glance. `detail`
// absent is normal (a title-only entry is valid) and `time` is set only for an entry recorded
// when it happened — a warning re-derived on every read carries none.
function issueLine(issue: EnvIssue): string {
  let line = '**' + ISSUE_WORDS[issue.severity] + ':** ' + escapeMarkdown(issue.title);
  if (issue.detail) {
    line += ' — ' + escapeMarkdown(issue.detail);
  }
  if (issue.time) {
    line += ' (' + issueTime(issue.time) + ')';
  }
  return line;
}

// The advisory setup status. In-progress vs terminal keys off a per-step `running`, not
// `overall`: the worker continues through failures, so `overall` flips to `failed` the instant
// one step fails while later steps are still going.
function setupLines(setup: SetupStatus): string[] {
  const steps = setup.steps || [];
  const running = steps.find((step) => step.status === 'running');
  if (running !== undefined) {
    return ['Setup running: ' + codeSpan(running.command)];
  }
  if (setup.overall === 'succeeded') {
    return ['Setup succeeded'];
  }
  const failed = steps.filter((step) => step.status === 'failed');
  if (failed.length === 0) {
    return ['Setup failed'];
  }
  const lines = ['Setup failed:'];
  for (const step of failed) {
    lines.push('• ' + codeSpan(step.command));
    if (step.outputTail) {
      // The worker's own tail, whole: it is already the end of the output, which is where the
      // error lands, and nothing here shortens it further.
      lines.push(codeBlock(step.outputTail));
    }
  }
  return lines;
}

// The env's exposed ports — the app ports plus each service's. A URL with an http(s) scheme is a
// link; a bare `host:port` (the L4 types) and a port with no URL at all are code text, since
// neither is something a hover can open.
function portLines(env: Environment): string[] {
  const entries: Array<{ label: string; url: string | null | undefined; port: number }> = [];
  for (const port of env.ports || []) {
    entries.push({ label: port.name + ' :' + port.port, url: port.url, port: port.port });
  }
  for (const service of env.services || []) {
    for (const exposed of service.exposedPorts || []) {
      entries.push({
        label: service.name + ' :' + exposed.port,
        url: exposed.url,
        port: exposed.port,
      });
    }
  }
  return entries.map(({ label, url, port }) => {
    if (url && (url.startsWith('http://') || url.startsWith('https://'))) {
      return '• [' + escapeMarkdown(label) + '](' + linkTarget(url) + ')';
    }
    if (url) {
      return '• ' + escapeMarkdown(label) + ': ' + codeSpan(url);
    }
    return '• ' + escapeMarkdown(label) + ': ' + codeSpan(':' + port);
  });
}

// The samba `/work` share in the Windows UNC form. The gates are `sambaHost`'s — the same three
// the row's folder button runs, so the line that names the share and the button that opens it are
// on the row together or not at all. No username: the share is authenticated but the client
// prompts for the account, so baking one in only makes the path wrong for everyone else.
function sambaLine(env: Environment): string | undefined {
  const host = sambaHost(env);
  if (host === undefined) {
    return undefined;
  }
  return 'Files (SMB): ' + codeSpan('\\\\' + host + '\\work');
}

// The whole hover, in the card's order: the status header, the label, the meta line, the issues
// channel, the setup section, the port links, the samba share and the Headlamp link.
export function environmentTooltip(env: Environment): string {
  let header = '**' + STATUS_WORDS[env.status] + '**';
  if (env.mode === 'recovery') {
    header += ' · **' + RECOVERY_WORD + '**';
  }
  if (env.statusReason) {
    header += ' — ' + escapeMarkdown(env.statusReason);
  }
  const lines: string[] = [header];

  // The label is the row's own; the env-id rides a second line only when a name is set, so it is
  // never printed twice.
  const label = displayName(env);
  lines.push('**' + escapeMarkdown(label) + '**');
  if (label !== env.envId) {
    lines.push(escapeMarkdown(env.envId));
  }

  let meta = escapeMarkdown(env.repo);
  if (env.ref) {
    meta += ' · ' + escapeMarkdown(env.ref);
  }
  meta += ' · ' + escapeMarkdown(env.profile);
  lines.push(meta);

  // Not gated on status: dead weight and a stale worker are warnings on a perfectly running env,
  // so a healthy env carrying one shows it.
  for (const issue of env.issues || []) {
    lines.push(issueLine(issue));
  }
  if (env.setup) {
    lines.push(...setupLines(env.setup));
  }
  // The ports are reachable only while the pod is up.
  if (env.status === 'running') {
    lines.push(...portLines(env));
  }
  const samba = sambaLine(env);
  if (samba !== undefined) {
    lines.push(samba);
  }
  // `logsUrl` is the controller's own short redirect, taken verbatim: the controller nulls it
  // exactly when its own route would 404, so a null means no line rather than a dead link.
  if (env.logsUrl) {
    lines.push('[Open in Headlamp](' + linkTarget(env.logsUrl) + ')');
  }
  return lines.join(HARD_BREAK);
}
