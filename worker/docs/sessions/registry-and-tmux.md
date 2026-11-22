# The session registry & tmux

The worker tracks multiple Claude sessions per env and restores them all on restart (D069). The
registry is the durable record; tmux is where the sessions actually run.

## Where state lives — the private state dir

The registry lives in the worker's private state directory, a **fixed literal path**
`/var/lib/kubecoder-worker` — **not** under the shared `/work` workspace and **not** read from any env
var. The controller provisions, chowns and mounts the per-env `<env-id>/state` directory there; the
worker treats the path as a fixed cross-half contract. Keeping the state daemon-private means other
components reach it through the worker's HTTP surfaces while there is a worker to ask: the
controller's one off-disk read is the registry below, and only for an env holding no worker-status
entry ([D099 as narrowed](../../../docs/architecture/topology.md)).

Two occupants, and only one is durable:

- **`runtime-state.json`** at the root — the registry of session entries (name, session id, cwd,
  last-activity, status, the optional nudge fields — `wasWorking` with its `wasWorkingShell`
  qualifier, `nudgeQueued` and `nudgeExclusion`, [restore-nudge.md](restore-nudge.md) — and the three
  optional display fields the turn boundary
  folds: `title` plus the `transcriptMtime`/`transcriptSize` pair its derivation was taken under
  ([session-title.md](session-title.md))). The **worker is its sole writer**, persisting it
  atomically with 2-space-indented JSON written to a `.tmp` sibling and renamed, so a reader or the
  monitor never sees a partial file. Reads are forgiving: a missing or malformed file decodes as "no
  sessions yet", and the decode is not strict, so a key no longer on the model is dropped rather than
  failing the row — and the next write, a typed marshal, retires it.
- **`headless-logs/`**, a subdirectory holding two append-only files per headless session, its
  condensed log and its raw file.
  Those are process-lifetime state, not durable record: the boot sweep deletes every file in that
  subdirectory and only that subdirectory ([headless-engine.md](headless-engine.md)).

A row carries no `mode` field: mode is synthesised as `interactive` at view time.

The row's stored **`lastActivityAt` is the fallback, not the answer.** It is seeded at create/restore,
overwritten by the `SessionStart` hook's report — which carries the hook script's wall-clock at
hook-fire — and then folded at every turn boundary, where it is replaced by the derivation itself
([../setup/claude-launch.md](../setup/claude-launch.md)). So the stored value is the last folded
derivation where one has landed, and the seed where none has. The **live surfaces derive** the field instead, from
the **message records** in the session's transcript (`session.DeriveLastActivity`, keyed by the row's
session id + absolute cwd per D041), and fall back to this stored value only when no last-message
instant is resolvable: an id the hook has not reported yet (the normal state on the optimistic create
path, D157), an absent/unreadable file, or a read window holding no timestamped record. The stored
value is still written by every path that wrote it before — it is the fallback that makes the
derivation total, and it is what a fresh row shows until its first turn lands. See
[the last-activity derivation](#the-last-activity-derivation) below.

There are **no marker files**. Instead, Claude's `SessionStart` hook POSTs a started-session **report**
to the worker's localhost endpoint (see [../setup/claude-launch.md](../setup/claude-launch.md) and
[../api/localhost-subpath.md](../api/localhost-subpath.md)). The daemon holds the report in memory (a
`session.ReportHolder` keyed by `$KUBECODER_SESSION_NAME`) and **folds** its authoritative session id +
last-activity + cwd into the registry under its own write (`FoldReport`), **regardless of report
arrival order** (before or after the manager's own launch/restore bookkeeping). Folding the report's
absolute cwd lets a row track a mid-session `cd` and self-heal on a registry rebuild (the cwd is folded
verbatim, never re-joined).

### A nested claude

Every descendant of a session inherits `$KUBECODER_SESSION_NAME`, so a `claude` started inside it — a
`claude -p` from a Bash tool call, a TUI in a tmux of its own — reports under the session's name. A
report whose `source` is `startup` against a row that already holds a **different** id is that nested
claude's: `ReportStarted` logs it and neither folds nor holds it (`nestedStart`, KC-230). The claude the
worker launched reports `startup` only against a row with no id yet: a fresh launch seeds the row
without one, and when a restore's resume does not survive, `restoreOne` blanks the stale id before the
fresh fallback's own `startup` arrives.

Only a fresh nested start is caught. A nested `claude --resume`/`--continue`, or `/clear` in a nested
TUI, reports `resume` or `clear` — the same as the session's own `/resume` and `/clear`, which must
keep re-pointing the row — so it still takes the row over, as before.

## The turn-boundary fold

Every Claude turn boundary folds the two values a turn moves — the derived `title` and
`lastActivityAt` — onto the registry (`FoldDisplayFields`, driven by the
[turn-boundary poke](../api/localhost-subpath.md#turn-boundary-poke)). It is snapshot-then-persist,
not a read-modify-write under one hold: the fold inputs are snapshotted under `m.mu`, the two
derivations run **off** the lock (WK-08), then the registry is re-read and persisted **once**.

- **Only where a row moved.** An idle boundary — a transcript whose derivation resolves what the row
  already holds — costs one `stat` per row and no write at all.
- **A derivation whose transcript keys moved is dropped, not written.** The persist requires the
  `(sessionId, cwd)` it derived under to still match the re-read row, so a report fold or a
  mid-session `cd` landing in the off-lock gap costs one boundary rather than a wrong title.
- **A transcript that could not be stat'd at all leaves the stored derivation standing** — it is the
  last one that was real — while `lastActivityAt` still folds.
- **The title stored is the derivation's own result**, absent where the chain resolved no label,
  never `Title`'s name substitution: the reader applies that, so a rename moves the fallback without
  touching a row. The stat pair is written whenever the transcript could be stat'd, title or no
  title, which is what makes the boot memo seed exact ([session-title.md](session-title.md)).
- **It declines outright under the shutdown mark**, the discipline every registry mutation keeps
  ([status-machine.md](status-machine.md)), so a hook landing during tmux teardown cannot displace
  the SIGTERM flip as the pod's last registry write. That decline is the only thing the fold logs: a
  successful one is the routine per-turn case, and a line per boundary per session would drown the
  log the rarer registry mutations are read in.

## Naming & the manager

`session.Manager` (`internal/session/manager.go`) is the single reusable seam over the registry,
serialising every read-modify-write behind one mutex (handlers, the monitor, the SIGTERM handler, and
the restore step all mutate it), so the state machine is race-free. Surface ③ and the localhost
sub-path drive the same primitives:

**Every mutation funnels through one writer, `Manager.write`** — which is therefore also the single
place a failed persist is *observed*. On success it fires the status-changed freshness poke (never on
failure, WK-08); on failure it emits **exactly one** `slog.Error` — `failed to persist session
registry` — carrying the **registry path**, the error, and the caller's `op` (`launch` / `stop` /
`reap` / `restore` / `restore-capture` / `queue-nudge` / `fold-report` / `fold-display` /
`nudge-exclusion-end` / `sigterm-flip`) and `name`,
then returns the error unchanged.
**No caller of `write` logs the write failure itself**: a caller-side log would double-log it, and a
caller that forgot one would be silent — which is exactly how a state-dir `EACCES` reached prd as a
bare 500 with nothing in the console (#197/#198). A new registry mutation gets this observability for
free by going through `write`.

That rule is about *the registry write*, not about the console as a whole. A failure that also fails
an enclosing operation still gets that operation's own, differently-framed record — a restore-time
write failure prints `failed to persist session registry` **and** `setup step failed` (`step`
`launch-claude`), because `setupstate.RunSetup` records every failing step. That second line is the
step's record, not a second log of the write, and it stays.

- **Names** are auto-assigned lowest-free in the `claude`, `claude-2`, `claude-3`, … scheme. That
  scheme is now **shared across both session kinds** (tmux + headless, D149): `session.NameAuthority`
  allocates the lowest-free name over the **union** of the durable tmux rows and the live headless set
  under one lock (`LowestFreeNameOver`), so a headless create and a tmux start never collide, and a
  `{name}` op dispatches to whichever kind owns it. See
  [headless-engine.md](headless-engine.md) for the authority and the headless kind.
- **Start** launches a fresh session in the resolved cwd and persists the entry **optimistically** —
  as soon as tmux has spawned Claude, without waiting out the survival poll (D157, the create path's
  optimistic open: see [../setup/claude-launch.md](../setup/claude-launch.md)). A failing spawn still
  persists nothing and emits nothing; a session that spawns and then dies is reaped by the background
  watch. It allocates its name through the cross-kind `NameAuthority` (over the union of the durable
  rows **and** the live headless set), so a tmux start and a headless create never collide; the
  reservation is released once the row persists (the durable read then covers it). The row is seeded
  **before** the hook report lands, so its session id starts empty and fills in on the fold.
- **Status** returns the interactive half of the unified status snapshot (`StatusSnapshot`, mode
  `interactive`), whose **`attached`** field comes from **daemon-side tmux-attach detection**
  (`session.AttachedTmuxSessions` → `tmux list-clients -F '#{client_session}'`, reached through the
  launcher's injectable `TmuxAttached` seam, mirroring `TmuxAlive`). That var is the **single**
  definition of the attached-session read:
  `kc session`'s reconnect picker reads the same one through its own seam
  ([connect-cli.md](connect-cli.md)), rather than a CLI-side copy. (The
  [phantom-attach reaper](phantom-attach-reaper.md) runs a `tmux list-clients` of its own, and that
  duplication is deliberate: it needs per-*client* rows, and it must fail loud where this one
  deliberately degrades to an empty set.) The cross-kind Drive coordinator
  (`internal/drive`) dispatches a `{name}` status/end to this manager or to the headless engine by
  which kind owns the name, and merges both kinds into the unified `GET /sessions` list.
- **Stop** kills the tmux session and removes the entry; idempotent (an unknown name is a no-op → 204).
- **RestoreAll** restores every entry on boot (the `launch-claude` step): skip-if-alive, resume→
  fresh-fallback keeping the slot (and blanking its stale id — [a nested claude](#a-nested-claude)),
  force `running`, and consume the nudge chosen for the row
  ([restore-nudge.md](restore-nudge.md)). It **seeds nothing** (D250) — an empty registry restores
  nothing and the step still completes, so the env reaches Ready with no sessions. A session exists
  because something asked for one; the worker never invents the first.

  **It takes the mutex per row, not across the loop.** One acquisition opens the restore — the nudge
  capture, its crash-path persist and the name list — and then each row is restored under its own,
  re-reading the registry inside that lock so every iteration is a whole
  read-modify-write cycle: an operation that landed in the gap between two rows is carried forward
  instead of being clobbered by a snapshot read before it, and a row a mid-boot `Stop` removed is
  skipped rather than resurrected. Each launch **blocks** on its survival poll
  ([../setup/claude-launch.md](../setup/claude-launch.md)), so a whole-loop hold would make any
  reader wait on the session *count*; per row it waits on the launches around it instead — the row
  holding the lock plus at most one more, because Go's mutex lets the loop's next iteration barge
  past a waiter that has not yet lost a round. That bound is what keeps a boot-time `GET /status`
  inside the controller's 15 s read timeout, which a whole-loop hold blows at roughly six rows.

  What the per-row lock gives up in atomicity it takes back through the **shutdown mark**: each of
  the loop's own acquisitions re-reads it, so the SIGTERM flip stays the last registry mutation of
  the pod's lifetime even when it lands between two rows ([status-machine.md](status-machine.md)).

  Nothing depends on the restore being atomic: the reaper gate opens on `RestoreAll`'s nil return
  rather than on the lock ([status-machine.md](status-machine.md)), the name authority allocates over
  the durable registry file whose rows are all present throughout, and skip-if-alive and `reapDead`'s
  in-lock re-checks were built for interleaving. A `List` — and so a `/status` — landing mid-restore
  reports a not-yet-restored row as `stopped`, derived from tmux liveness like every other row, and
  each restored row's write pokes the controller to re-read.

## The last-activity derivation

`lastActivityAt` is derived from the **message records** in the session's transcript, never the file's
mtime, and every interactive surface runs the same derivation off the manager mutex. The rules, the
measured evidence behind them and the accepted read cost: [last-activity.md](last-activity.md).


## Exact-match tmux targeting

Every tmux `-t` site — has-session, kill, attach — uses `TmuxTarget(name)` = `"=" + name`. The leading
`=` disables tmux's prefix matching, so an op on `claude` never accidentally crosses `claude-2`. This
single helper is shared by the manager and the attach CLI.
