# The last-activity derivation

`lastActivityAt` means **when the session's last message landed**. For an interactive session the
worker derives it from the **message records inside that session's transcript** — never the file's
mtime (D164), which Claude Code's own untimestamped bookkeeping writes move without a message ever
landing: the newest `timestamp` carried by a record in the file's bounded tail window
(`scanTranscriptTail`). The transcript's location is resolved through the **same** single site the
title derivation uses ([session-title.md](session-title.md)) — one path-resolution and cwd-encoding
helper, so the two derivations can never disagree about where a transcript lives.

## The rules

- **The discriminator is the `timestamp` field, not a list of type names.** Every message-ish record
  carries a `timestamp`, every bookkeeping type carries none, and no type appears both ways. A
  type-name allow/deny list would go stale the next time Claude Code adds a type.
- **Subagent (sidechain) turns never reach it.** Claude writes them to separate per-agent files that
  the transcript resolver never resolves to. The field tracks the session's **main-thread**
  conversation.
- **It takes the newest timestamp in the window, not the last record's.** Records are not ordered by
  timestamp on disk, and scanning for the max costs nothing over a scan already being run.
- **It is a bounded on-demand read** of roughly the last 128 KB. Nothing is watched, polled, retried or
  cached; there is no fsnotify in the worker.
- **It never errors and never panics.** With no resolvable last-message instant it falls back to the
  registry row's stored timestamp. That covers an empty session id, an absent or unreadable file,
  malformed or half-written records — Claude may be appending as the worker reads — and a read window
  holding only bookkeeping.
- **An older last-message instant is not clamped.** A resumed session whose hook just fired but whose
  last message predates the resume reports that message's instant. The field means the last message,
  and a `max()` against the row would silently substitute the resume time for it.
- **Headless sessions are not part of this.** They are not in the registry and have no transcript; the
  engine's value is its idle clock, which every request to the session resets, reads included
  ([headless-engine.md](headless-engine.md#the-1-hour-idle-reaper)), and the cross-kind merge leaves a
  headless view's value exactly as the engine produced it.

## One derivation, every surface

The field cannot mean one thing on the bot's list and another in `kc session status`: the surface-③
list, the localhost list and the status snapshot all enrich through the manager. The session set on
`/status` is the surface-③ list's own merge under another front door
([../api/surface-3.md](../api/surface-3.md#get-status-carries-the-session-set)), so it inherits the
derivation rather than adding one. The environment's last use reads the same derivation with **no**
fallback ([../env-use.md](../env-use.md)): the stored value can carry a restore's or a hook's
wall-clock, and a restart is not use.

## The cost, and where the read runs

**The read runs off the manager mutex, on every surface.** `List`, `ListLocal` and `Status` are
**snapshot-then-enrich**: the registry read and the tmux liveness/attach sample happen under the lock,
the lock is released, and only then is the transcript read.

`ListLocal`'s most-recently-active-first **sort also runs off the lock and keys on the derived value**:
a list must be ordered by what it displays, not by the stored timestamp some of its rows fell back to.

Every manager surface (`List`, `ListLocal`, `Status`) pays, per session, one bounded tail read for
this derivation plus the title derivation's read ([session-title.md](session-title.md)). `/status`
pays it too, through `List`, and that is the surface whose cadence matters: the controller pulls
`/status` once per northbound poke, and a turn boundary is one of the things that pokes
([../api/notifications.md](../api/notifications.md)). The boundary itself pays a round first — the
fold derives both values before it writes
([registry-and-tmux.md](registry-and-tmux.md#the-turn-boundary-fold)) — so a turn costs two bounded
tail reads per session: the fold's, and the `/status` pull's. For the title beside it the second
round is warm, one `os.Stat`, because the fold's derivation is what filled the memo. The two reads
stay separate because the two seams are injected and consumed independently, and their read models
differ: this one is an uncached bounded tail scan, the title a memoized whole-file read.
