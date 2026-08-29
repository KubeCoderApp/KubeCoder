// Pure, vscode-free decision logic for the session-restore extension (slice 034).
//
// planRestore() takes plain data — the parsed SessionView array, the open
// workspace-folder path strings, and the session names the already-open panels are
// attached to — and returns the ordered list of panel descriptors to open. It
// performs no I/O and imports nothing at runtime — both type imports below erase —
// so it is fully unit-testable under `node --test` with no live VS Code host (the
// central testability constraint, design Decision 4 / LV-03).
//
// That third argument is an identity list, NOT a list of terminal titles. The
// caller reads it off each terminal by either of the two routes an identity takes —
// the injected session name (lib/terminal.ts `sessionNameOfTerminal`) or the name
// recorded against the panel's injected launch id (lib/commands.ts
// `launchIdOfTerminal`, slice 131) — and terminals this extension did not create
// carry neither and contribute nothing. Keying the dedup on the displayed name
// instead would key it on a value the UI owns and Claude Code rewrites once the tab
// carries its live title — see lib/terminal.ts for why the identity is injected
// rather than displayed.

import type { SessionView } from '../contracts/contracts';
import type { OpenSessionSignal } from './events';

// A wire shape AS RECEIVED: every member of the declaration widened to `unknown` and
// optional. A declared type is a promise about the wire, not a fact about the value in
// hand — `fetchSessions` checks the localhost envelope's `sessions` for array-ness and
// never an entry, and a decoded frame is whatever the socket delivered — so the guards
// below take this rather than the declaration, which is what keeps them the check
// instead of leaving the type to stand in for one. Derived from the declaration and
// restating no field: a contract rename breaks the compile here too.
export type AsReceived<T> = { [K in keyof T]?: unknown };

// What isWellFormed establishes, and the only two members any guard here reads. Both
// shapes this module decides over carry them under the same names with the same declared
// types — a `SessionView` off the localhost list and the `OpenSessionSignal` off the SSE
// channel — so the guard is written over the pair rather than over either concrete one.
type WellFormed = Pick<SessionView, 'name' | 'cwd'>;

// A panel descriptor is plain data, NOT a wire type: nothing sends or receives one.
// `name` is the panel's identity (the dedup key extension.ts injects into the terminal),
// NOT its title — nothing here sets a title. takeFocus is true only for index 0 of the
// ordered result.
export interface PanelDescriptor {
  name: string;
  cwd: string;
  shellPath: string;
  shellArgs: string[];
  takeFocus: boolean;
}

// The attach runs as the terminal's OWN process (slice 071, R5/R6), so a descriptor
// carries an executable and an argument vector rather than a command string for a
// shell to interpret.
//
// `kc` is deliberately a bare name resolved off PATH, not an absolute path. The
// controller sets PATH as a pod-spec env entry on the dev container, leading with
// `/opt/kubecoder/bin`, so the kubelet has it in place before any process in the
// container starts and it is inherited down to the VS Code server's terminals.
// `/opt/kubecoder` is the controller-owned WORKER_MOUNT_ROOT whose derived uses are
// kept in one place; hard-coding it here would add a use outside that guarantee.
const ATTACH_EXECUTABLE = 'kc';

// The session name is its own argv element, never interpolated into a command
// string: with no shell in the panel there is no word-splitting or quoting layer for
// a name to have to survive.
function attachArgs(name: string): string[] {
  return ['session', 'attach', name];
}

// A session is well-formed when it is running and carries a non-empty name + cwd.
// Malformed entries (missing/empty name or cwd) are dropped one by one (REQ-15),
// never treated as fatal — which is why a list entry is taken as possibly absent
// altogether: the envelope was checked for array-ness, its entries never.
export function isRunning(session: AsReceived<SessionView> | null | undefined): boolean {
  return session?.state === 'running';
}

// Generic so the narrowing ADDS the two established members rather than replacing the
// shape: a signal keeps its `launchId` past the guard.
export function isWellFormed<T extends AsReceived<WellFormed>>(session: T): session is T & WellFormed {
  return (
    typeof session.name === 'string' &&
    session.name.length > 0 &&
    typeof session.cwd === 'string' &&
    session.cwd.length > 0
  );
}

// A headless (programmatic) session has no tmux to attach, ever, so it is never a
// restore target: attaching its name would poll for a session that cannot appear
// and exit non-zero, leaving a dead panel — and, sorting first, it could take
// index 0 and steal focus. A headless view is running + named + cwd-carrying, so
// it passes every check above; `mode` is the only thing that tells the kinds apart.
//
// The localhost list is tmux-only TODAY, so this drops nothing yet — it lands
// ahead of the worker unifying the list across both kinds (slice 087) so that
// intermediate state is never broken. Its inertness is pinned by unit tests.
//
// This is an EXCLUSION predicate (drop `headless`), not an interactive-allowlist,
// and that asymmetry is deliberate: an absent or unrecognised `mode` is KEPT
// (fail-open). `mode` is required on the wire, so absence is not a real case; but
// the two readings fail very differently. Fail-open's worst case on an unexpected
// value is the pre-filter behaviour (a panel that would have opened anyway);
// fail-closed's worst case is opening ZERO panels against a worker that does not
// send `mode` — a silent, total regression of session restore. Mirrors the
// worker-side client filter `isHeadless` (`internal/sessioncli/cli.go`), which
// excludes the same way for the reconnect/attach picker.
export function isHeadless(session: AsReceived<SessionView>): boolean {
  return session.mode === 'headless';
}

// The window-id routing rule (slice 071, R1). This is the ONE statement of the
// predicate on this side of the wire: the worker states the same rule in
// `opensession.Accepts` and reads it to compute deliverability, so the two sides
// must agree — a disagreement makes `kc` report a panel that never opens.
//
// This window ACCEPTS a signal iff the SIGNAL carries no window id, OR this window
// has no minted id, OR the two are equal. The compare is verbatim, with no
// normalisation or case-folding: the id is an opaque token (mirrors the D082/D087
// verbatim-compare discipline the cwd scoping already follows).
//
// Both empty cases accept, and that asymmetry is deliberate — the same fail-open
// reasoning as isHeadless above. A signal with no window id is the bot / plain
// pod-shell path, which must keep opening in every window (the pre-R1 behaviour);
// and a window whose mint or injection failed keeps opening everything rather than
// nothing, because a window that silently opens NO panel is a total regression of
// session restore, while one that opens too many is merely the pre-R1 behaviour.
//
// A non-string windowId on either side reads as absent, for that same asymmetry.
// The worker omits the field when empty and never sends a non-string, so it is not
// a real case — but coercing one to a string would match no window at all and drop
// the panel in every window, which is the failure worth avoiding. Both sides are
// therefore taken un-narrowed rather than as the strings they are declared to be.
export function acceptsSignal(
  signal: AsReceived<OpenSessionSignal> | null | undefined,
  windowId: unknown
): boolean {
  const signalId = signal && typeof signal.windowId === 'string' ? signal.windowId : '';
  const ownId = typeof windowId === 'string' ? windowId : '';
  return signalId === '' || ownId === '' || signalId === ownId;
}

// The launch-id rule (slice 131, R2) — the second thing an open-session frame can
// mean. A frame carrying a launch id THIS window minted is not a session to open: it
// is the Start Claude Session panel running that `kc` reporting which session its
// picker landed on, so the caller records the name against that panel and opens
// nothing. Every other frame is decided by acceptsSignal + planOpen exactly as before.
//
// `launchIds` are the ids read off the panels this window launched that are still
// OPEN, so a frame naming a panel that has since closed is not one of them and takes
// the ordinary path — which is what keeps a recorded identity from outliving its
// panel and suppressing a restore forever.
//
// Deliberately NOT composed with acceptsSignal: the window that minted the id is the
// one that recognises it, whatever window id the frame carries. A window whose own
// window-id mint failed injects none, so its launch's frame is addressed to nobody and
// every window accepts it — the launching one still records it here, and the fail-open
// cost of a failed mint (another window may open a panel on that session) is left
// exactly as it is rather than made worse.
export function isOwnLaunch(
  signal: AsReceived<OpenSessionSignal> | null | undefined,
  launchIds: readonly unknown[] | undefined
): boolean {
  if (!signal || !isWellFormed(signal)) {
    return false;
  }
  const id = typeof signal.launchId === 'string' ? signal.launchId : '';
  const minted: readonly unknown[] = Array.isArray(launchIds) ? launchIds : [];
  return id !== '' && minted.includes(id);
}

// A folder F owns cwd when cwd === F or cwd is nested under F. The boundary
// compare uses F + "/" so a string prefix that is not a path boundary does NOT
// match (folder "/work/a" must NOT own cwd "/work/ab"). Verbatim string compare,
// no normalisation/realpath (mirrors the D082/D087 verbatim-compare discipline).
// An empty folder string owns nothing — guard it so it cannot scope-in every
// absolute cwd via cwd.startsWith("/") (or "".startsWith("")).
export function folderOwns(folder: string, cwd: string): boolean {
  return folder.length > 0 && (cwd === folder || cwd.startsWith(folder + '/'));
}

// Of the folders that own cwd, return the longest-matching one (the owning
// folder, REQ-06), or null if none own it. Longest match assigns each session to
// exactly one folder so a session under nested folders opens once.
export function longestOwningFolder(folders: readonly string[], cwd: string): string | null {
  let best: string | null = null;
  for (const folder of folders) {
    if (folderOwns(folder, cwd)) {
      if (best === null || folder.length > best.length) {
        best = folder;
      }
    }
  }
  return best;
}

// Numeric-aware name compare so `claude` < `claude-2` < `claude-10` (REQ-08),
// rather than the lexicographic order where `claude-10` would precede `claude-2`.
export function compareNames(a: string, b: string): number {
  return a.localeCompare(b, undefined, { numeric: true });
}

export function planRestore(
  sessions?: readonly AsReceived<SessionView>[],
  workspaceFolders?: readonly string[],
  openSessionNames?: readonly string[]
): PanelDescriptor[] {
  const folders = Array.isArray(workspaceFolders) ? workspaceFolders : [];
  const openNames = Array.isArray(openSessionNames) ? openSessionNames : [];
  const list = Array.isArray(sessions) ? sessions : [];

  // 1. Keep only well-formed running INTERACTIVE sessions. Dropping headless
  //    views here — before scoping, sorting, dedupe and descriptor construction —
  //    is what guarantees one can never produce a panel nor land on index 0 and
  //    steal focus.
  let candidates: WellFormed[] = [];
  for (const session of list) {
    if (isRunning(session) && isWellFormed(session) && !isHeadless(session)) {
      candidates.push(session);
    }
  }

  // 2. Scope by workspace folders. No folders -> open every running session
  //    (no-folders-opens-all, REQ-07). Otherwise keep only those owned by some
  //    folder (longest match decides the owner; unowned sessions are dropped).
  if (folders.length > 0) {
    candidates = candidates.filter(
      (session) => longestOwningFolder(folders, session.cwd) !== null
    );
  }

  // 3. Order numeric-aware by name (REQ-08) before deduping so the kept
  //    occurrence of any name is deterministic (the first in sorted order).
  candidates.sort((a, b) => compareNames(a.name, b.name));

  // 4. Dedupe by name in a single pass: seed `seen` from the session names the
  //    already-open panels carry (REQ-12) and skip any session whose name is
  //    already seen, folding the already-open dedupe and the within-list dedupe (a
  //    defensive guard against two candidates sharing a name) into one step.
  const seen = new Set<string>(openNames);
  const unique: WellFormed[] = [];
  for (const session of candidates) {
    if (seen.has(session.name)) {
      continue;
    }
    seen.add(session.name);
    unique.push(session);
  }

  // 5. Map to panel descriptors; only index 0 takes focus (REQ-11). The attach is
  //    carried as an executable + argv because extension.ts launches it as the
  //    terminal's own process (shellPath/shellArgs) rather than typing a line into a
  //    shell: no shell is created, so nothing is recorded in ~/.bash_history and no
  //    static tab title is pinned. `kc session attach` itself needs nothing a shell
  //    would have provided — it reads no environment variables and is
  //    cwd-independent — and it execs into `tmux attach` in the same process, so
  //    when it exits the terminal's process has exited and VS Code disposes the
  //    panel. That last property is what the old `exec` prefix was manufacturing,
  //    and it is what keeps the double-open guard honest: no dead pane lingers in
  //    `vscode.window.terminals` to match a later re-open and suppress it forever.
  //    Operator-attested on a live env (2026-07-25) — killing a session's tmux
  //    closes its panel immediately. A VS Code *task* terminal is a different path
  //    with its own close semantics, and is not what the extension creates.
  return unique.map((session, index) => ({
    name: session.name,
    cwd: session.cwd,
    shellPath: ATTACH_EXECUTABLE,
    shellArgs: attachArgs(session.name),
    takeFocus: index === 0,
  }));
}

// planOpen() is the pure decision for the live SSE open-on-event path (slice 047).
// It takes one open-session signal (the worker's Signal — no `state` field, since it is
// emitted only on a genuine create/open), the session names the already-open panels are
// attached to, and THIS window's own minted id, and returns a single panel descriptor or
// null to skip.
//
// Its second argument is the same identity list planRestore takes, from the same
// source and with the same meaning — not a list of terminal titles.
//
// It reuses the well-formed check, the identity-keyed dedup, and the descriptor shape
// from the restore flow, but deliberately differs from planRestore on two points
// (the slice 047 clarifications):
//   - C1: takeFocus is ALWAYS false — an async Telegram/CLI-created session must
//     never yank focus from whatever the operator is doing; revealing the panel
//     still makes it appear immediately. No index-0 exception on this path.
//   - C4: NO workspace-folder scoping (planRestore step 2). Applying it would
//     silently drop a cross-folder open from the picker's Reconnect tab, whose cwd
//     may be outside any window folder; open in the carried cwd regardless.
//
// The window-id check (slice 071, R1) COMPOSES with those, it does not replace
// them: a malformed signal is still skipped, and a signal this window accepts is
// still deduped by name. The worker fans every signal out to every window whatever
// it declared — routing is decided here, so a window that declines a signal can
// say so in its own output channel rather than never seeing it.
export function planOpen(
  signal: AsReceived<OpenSessionSignal> | null | undefined,
  openSessionNames?: readonly string[],
  windowId?: unknown
): PanelDescriptor | null {
  if (!signal || !isWellFormed(signal)) {
    return null;
  }
  if (!acceptsSignal(signal, windowId)) {
    return null;
  }
  const openNames = Array.isArray(openSessionNames) ? openSessionNames : [];
  if (openNames.includes(signal.name)) {
    return null;
  }
  return {
    name: signal.name,
    cwd: signal.cwd,
    shellPath: ATTACH_EXECUTABLE,
    shellArgs: attachArgs(signal.name),
    takeFocus: false,
  };
}

// The desktop extension's attach (slice 181, R26/R27) — the third thing that opens a
// session panel, beside the boot restore and the open-session signal. It is handed a
// session NAME and resolves everything else off the worker's own list, so the folder a
// panel attaches in is the one the session runs in rather than one its caller supplied.
//
// The checks are planRestore's, minus the two that belong to a restore: no
// workspace-folder scoping (the operator picked this session, wherever it runs — planOpen's
// C4 reason) and no ordering, since one name yields at most one panel. What stays is the
// well-formed check, the running check and the headless exclusion — a headless session has
// no tmux to attach, ever, so attaching its name would poll for a session that cannot
// appear and leave a dead panel.
//
// The name dedup is deliberately NOT here: openPanel already re-reads the live panels and
// skips a session that has one, and keeping that the single guard is what leaves the
// already-open case exactly as it behaves today (slice 181, R28 — focusing that panel is
// out of scope).
//
// takeFocus is TRUE, unlike planOpen's: the press that reaches here is in this window and
// names this panel, so there is no other work for it to yank focus from.
export function planAttach(
  name: unknown,
  sessions: ReadonlyArray<AsReceived<SessionView>> | null | undefined
): PanelDescriptor | null {
  if (typeof name !== 'string' || name.length === 0) {
    return null;
  }
  const list = Array.isArray(sessions) ? sessions : [];
  for (const session of list) {
    if (!isWellFormed(session) || session.name !== name) {
      continue;
    }
    if (!isRunning(session) || isHeadless(session)) {
      return null;
    }
    return {
      name,
      cwd: session.cwd,
      shellPath: ATTACH_EXECUTABLE,
      shellArgs: attachArgs(name),
      takeFocus: true,
    };
  }
  return null;
}
