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
import { displayName } from './fleet';

// The scheme of a row's synthetic `resourceUri`. It addresses no file and nothing opens it: it
// exists so P9's FileDecorationProvider has a resource to key the attached-environment marker on,
// the mechanism git tints Explorer rows with (R15). A provider is called for every resource in
// the workbench, so the scheme is what tells this extension's rows from everything else's.
export const ENV_ROW_SCHEME = 'kubecoder-env';

// Env-ids are DNS-label-safe (D027, controller/src/kubecoder_controller/naming.py), so the id
// needs no escaping to sit in a URI path.
export function environmentResourceUri(env: Environment): string {
  return ENV_ROW_SCHEME + ':/' + env.envId;
}

export interface RowIcon {
  // A codicon id, and a registered theme-colour id to tint it with.
  icon: string;
  color: string;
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

// The icon a row shows — a function of the status AND the issues channel, not the status alone
// (`_env_icon`, bot/src/kubecoder_bot/render.py:998): a running env carrying a warning takes the
// warning icon its hover's `Warning:` line leads with, so the row cannot read healthy while the
// hover reports a problem. Every other status keeps its own icon.
export function statusIcon(env: Environment): RowIcon {
  const warned = (env.issues || []).some((issue) => issue.severity === 'warning');
  if (env.status === 'running' && warned) {
    return { icon: 'warning', color: 'charts.yellow' };
  }
  return STATUS_ICONS[env.status];
}

// Every operator-facing string off the wire is escaped before it lands in the hover's Markdown:
// a repo, a name or an issue title is prose, not markup, and an underscore in it must not turn
// the rest of the line into emphasis.
function escapeMarkdown(value: string): string {
  return value.replace(/[\\`*_{}[\]()#+\-.!<>|~]/g, '\\$&');
}

// A link destination inside `[label](…)`: the characters that would end the destination early or
// start a title, percent-encoded. Everything else is the controller's own link, verbatim.
function linkTarget(url: string): string {
  return url.replace(
    /[()<> ]/g,
    (character) => '%' + character.charCodeAt(0).toString(16).toUpperCase()
  );
}

function longestBacktickRun(value: string): number {
  let longest = 0;
  for (const run of value.match(/`+/g) || []) {
    longest = Math.max(longest, run.length);
  }
  return longest;
}

// An inline code span around an arbitrary string. The delimiter is one backtick longer than the
// longest run inside it and content that starts or ends with a backtick is padded — markdown's
// own rule for embedding backticks, so a command carrying one survives the span rather than
// closing it early.
function codeSpan(value: string): string {
  const fence = '`'.repeat(longestBacktickRun(value) + 1);
  const pad = value.startsWith('`') || value.endsWith('`') ? ' ' : '';
  return fence + pad + value + pad + fence;
}

// A fenced block, for the setup tail. Same rule, floored at the three backticks a fence needs.
function codeBlock(value: string): string {
  const fence = '`'.repeat(Math.max(longestBacktickRun(value) + 1, 3));
  return fence + '\n' + value + '\n' + fence;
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

// The samba `/work` share in the Windows UNC form, under the bot's three gates: the
// deployment-wide capability says the sidecar is COMPOSED, so the env being up and its DNS name
// being populated sit on top of it rather than being folded into it. No username — the share is
// authenticated but the client prompts for the account, so baking one in only makes the path
// wrong for everyone else.
function sambaLine(env: Environment): string | undefined {
  if (!env.capabilities.samba.enabled) {
    return undefined;
  }
  if (env.status !== 'running' || !env.endpoints.dnsName) {
    return undefined;
  }
  return 'Files (SMB): ' + codeSpan('\\\\' + env.endpoints.dnsName + '\\work');
}

// Lines are joined by a markdown hard break rather than a blank line, so the hover reads as one
// card instead of a stack of paragraphs. Bullets are the bot's `•` and not a markdown list, which
// would need block boundaries the hard breaks do not give.
const HARD_BREAK = '  \n';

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
