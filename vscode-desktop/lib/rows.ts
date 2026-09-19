// What a row in any of this extension's views is built out of: the icon pair the entry point turns
// into a `ThemeIcon`, and the Markdown primitives a hover is assembled from.
//
// Four renderers share these — the environment row (env-row.ts), an environment's session rows
// (sessions.ts), the timer row (timers.ts) and the capacity view (capacity.ts) — so the escaping
// rules sit in one place and cannot drift apart between the hovers. Every one of those hovers is
// built out of wire text, and none of them may be flagged `supportThemeIcons`: that flag iconifies
// every `$(name)` in the value, and a code span cannot escape it (a backslash inside one is a
// backslash).
//
// `vscode`-free like the rest of lib/.

// A codicon id and a registered theme-colour id to tint it with.
export interface RowIcon {
  icon: string;
  color: string;
}

// Lines are joined by a Markdown hard break rather than a blank line, so a hover reads as one
// card instead of a stack of paragraphs. Bullets are the bot's `•` and not a Markdown list, which
// would need block boundaries the hard breaks do not give.
export const HARD_BREAK = '  \n';

// Every operator-facing string off the wire is escaped before it lands in a hover's Markdown: a
// repo, a name or a session title is prose, not markup, and an underscore in it must not turn the
// rest of the line into emphasis.
export function escapeMarkdown(value: string): string {
  return value.replace(/[\\`*_{}[\]()#+\-.!<>|~]/g, '\\$&');
}

// A link destination inside `[label](…)`: the characters that would end the destination early or
// start a title, percent-encoded. Everything else is the controller's own link, verbatim.
export function linkTarget(url: string): string {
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
export function codeSpan(value: string): string {
  const fence = '`'.repeat(longestBacktickRun(value) + 1);
  const pad = value.startsWith('`') || value.endsWith('`') ? ' ' : '';
  return fence + pad + value + pad + fence;
}

// A fenced block, for the setup tail. Same rule, floored at the three backticks a fence needs.
export function codeBlock(value: string): string {
  const fence = '`'.repeat(Math.max(longestBacktickRun(value) + 1, 3));
  return fence + '\n' + value + '\n' + fence;
}
