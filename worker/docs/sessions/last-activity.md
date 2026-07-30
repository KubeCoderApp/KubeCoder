# The last-activity derivation

`lastActivityAt` means **when the session's last message landed**. For an interactive session the
worker derives it from the **message records inside that session's transcript**: the newest
`timestamp` carried by a record in the file's bounded tail window (`scanTranscriptTail`). The
transcript's location is resolved through the **same** single site the title derivation uses
([session-title.md](session-title.md)) — one path-resolution and cwd-encoding helper, so the two
derivations can never disagree about where a transcript lives.

## Not the file's mtime (D164)

That was tried, deployed, and falsified. Claude Code writes its own **untimestamped bookkeeping**
records to the same transcript, so the file's mtime tracks those writes as well as real turns. Live
against prd, a resume with *no new message at all* appended a bookkeeping line and moved the field 58s
forward, twice — and **a deploy resumes every session**, so every session reported last-activity ≈
deploy time, which is the very symptom the derivation exists to remove.

It is not merely resume-fragile. Sampling the live session transcripts, **~92% end on an untimestamped
bookkeeping line** rather than a message: mtime is structurally the wrong signal, and it is worst on an
idle session — exactly the session an operator asks "when was this last active?" about.

## The rules

- **The discriminator is the `timestamp` field, not a list of type names.** Measured over the 2,157
  live session transcripts (355,544 timestamped records) the split is total and clean: every
  message-ish record carries a `timestamp`, all 10 bookkeeping types carry none, and **no type ever
  appears both ways**. The same split holds across the wider corpus including subagent files. A
  type-name allow/deny list would go stale the next time Claude Code adds a type.
- **Subagent (sidechain) turns never reach it.** Claude writes them to separate per-agent files that
  the transcript resolver never resolves to. The field tracks the session's **main-thread**
  conversation.
- **It takes the newest timestamp in the window, not the last record's.** Records are not ordered by
  timestamp on disk — 328 of 386 sampled transcripts are non-monotonic, and in 4 the final timestamped
  record is not the newest. Scanning for the max costs nothing over a scan already being run.
- **It is a bounded on-demand read** of roughly the last 128 KB. Nothing is watched, polled, retried or
  cached; there is no fsnotify in the worker.
- **It never errors and never panics.** With no resolvable last-message instant it falls back to the
  registry row's stored timestamp. That covers an empty session id, an absent or unreadable file,
  malformed or half-written records — Claude may be appending as the worker reads — **and a read window
  holding no timestamped record**, which is reachable rather than theoretical: 73% of live transcripts
  exceed the window, and a window can hold only bookkeeping.
- **An older last-message instant is not clamped.** A resumed session whose hook just fired but whose
  last message predates the resume reports that message's instant. The field means the last message,
  and a `max()` against the row would silently substitute the resume time for it.
- **Headless sessions are not part of this.** They are not in the registry and have no transcript; the
  engine keeps its own per-message clock ([headless-engine.md](headless-engine.md)), and the cross-kind
  merge leaves a headless view's value exactly as the engine produced it.

## One derivation, every surface

The field cannot mean one thing on the bot's list and another in `kc session status`: the surface-③
list, the localhost list and the status snapshot all enrich through the manager, and
`/status.claudeCode` — which reads the registry directly, with no manager at all — calls the same
shared function ([../capabilities/claude-code.md](../capabilities/claude-code.md)).

## The cost, and where the read runs

**The read runs off the manager mutex, on every surface.** `List`, `ListLocal` and `Status` are
**snapshot-then-enrich**: the registry read and the tmux liveness/attach sample happen under the lock,
the lock is released, and only then is the transcript read. That matters more since the derivation
became a bounded record read rather than a stat — holding the lock across it would be a worse
regression than it already was.

`ListLocal`'s most-recently-active-first **sort also runs off the lock and keys on the derived value**:
a list must be ordered by what it displays, not by the stored timestamp some of its rows fell back to.

The cost, stated plainly and accepted: every manager surface (`List`, `ListLocal`, `Status`) pays,
per session, one bounded tail read for this derivation plus the title derivation's read — a stat
when the title's `(mtime, size)` memo is warm, a whole-file scan only when the transcript changed
([session-title.md](session-title.md)). Both run off-lock. The two reads stay separate because the
two seams are injected and consumed independently — `/status.claudeCode` calls this derivation with
no manager at all — and their read models differ: this one is an uncached bounded tail scan, the
title a memoized whole-file read, so folding them into one seam would hand one of the two the wrong
read model. Measure before folding.
