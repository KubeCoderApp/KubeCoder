# The session title

Every session view and every status snapshot the worker serves carries a required, never-empty
`title` — the display label `kc session list`, the `--ui` Reconnect tab and `kc session status`
render it verbatim, and the MCP adapter's `SessionInfo` passes it through unchanged. The bot reads
the same wire value on its session-list button and its detail screen, length-capping it for
display. The worker owns what it resolves to; no consumer re-derives it or applies a second
`title or name` fallback (that would be a second implementation of a settled rule).

## What it resolves to

The derivation (`TranscriptTitler`, `internal/session/title.go`) is a port of **Claude Code
v2.1.220's own resume-list title algorithm** — the record fold, the prompt normalizer and the
precedence chain (`P4l`), extracted verbatim in
`KubeCoderSpecs/slices/126_session_title_identification/claude_resume_algorithm.md`: same fold, same
precedence, same normalizer regexes as the `/resume` list's own entry builder. The rendered labels
are not guaranteed identical, though, and the read window is not the only reason. Go's string and
regexp semantics are not JS's, so the normalizer itself can disagree with the source on exotic
whitespace and line terminators. Claude's direct-from-disk resume path (`opr`) applies that
precedence to a 64 KB head plus a 64 KB tail, where this reads the whole file, so on a transcript
over 128 KB whose only title record sits in the middle Claude's scan misses the record this
derivation finds; `opr` also extracts by string-scanning those blobs for literal `"aiTitle":"`-style
substrings, where this derivation folds parsed JSON records, so a transcript under 128 KB can
diverge too.

In file order, every record contributes to a fold; the chain then resolves `customTitle` → `aiTitle`
→ `lastPrompt` → the record-level `summary` field → the first normalized prompt (with a
`<command-name>` capture as its first-wins fallback), an empty string at each level falling through.
A sidechain transcript resolves nothing. When no display string resolves — an empty sessionId (the
pre-first-report state on the optimistic create path; a headless session bound to no conversation
yet), a missing or unreadable transcript, or a transcript resolving no string — the result is the
**session's registry name**, which is why the field is never empty and why the derivation never
errors.

## The read, and the cache

Unlike the last-activity derivation's bounded tail scan, this is a **whole-file** read: the value a
level needs (an `aiTitle` emitted once, early in a long session) can sit anywhere in the file. Each
derivation is memoized in the daemon's memory per transcript on the `(mtime, size)` pair — a warm
call is one `stat`. The transcript is append-only, so every new record moves the size and a grown
transcript is never served stale; the key is captured before the read, so a mid-read append can only
store newer content under an older key, which the next stat invalidates. The pair is exact for that
append-only file, not for arbitrary edits: an in-place rewrite leaving both size and mtime unchanged
is a cache hit and serves the old title, which `TestTitleCacheOnMtimeAndSize` pins deliberately. The
cache stores the **chain's** result, not the name-substituted one: a rename changes the fallback
without invalidating any entry.

**The memo survives the pod.** Each turn boundary folds the derivation — its title and the
`(mtime, size)` it was taken under — onto that session's registry row
([registry-and-tmux.md](registry-and-tmux.md#the-turn-boundary-fold)), and `SeedTitleMemo` primes
the in-memory map from those rows at boot, straight after the manager is built. One shape carries
all three roles: `TitleDerivation` is the memo's entry, `Derive`'s return and the row's stored
triple, which is what makes the seed exact — a stored derivation that resolved *no* label is still a
derivation the next process can skip re-paying, so it is seeded like any other. Live behaviour is
untouched: the seeded entry is invalidated by the same `(mtime, size)` rule as one this process
derived, so the first read after a restart re-parses only where the transcript actually moved.
Transcript location comes from the same single resolution site every
transcript reader uses (`transcriptPath`/`encodeCwd`, D041) — exactly one component in the system
knows Claude's on-disk layout, and it is this one (R9: the controller never reads the home folder;
the title travels north on the wire view instead).

## One derivation, every surface

The title is **not** a localhost-only enrichment: `List` (surface ③) and `ListLocal` (the localhost
list) both derive it through the manager's one enrich step; `Status` derives it at its own site,
after `statusTarget` returns and releases the lock; and the headless engine derives it on every
boundary that hands out a `SessionView` or a `StatusSnapshot` (`ListViews`, `Create`, and every
`GetSession` return). All three manager paths call the same `TitleDeriver` off the same lock, so
they can never disagree. `/status` carries the same `List` merge, so the label a controller learns
from a poke is that one too ([../api/surface-3.md](../api/surface-3.md#get-status-carries-the-session-set));
a turn boundary pokes precisely so a moved title is pushed rather than waited for
([../api/notifications.md](../api/notifications.md)). The controller proxies ③, so the bot and the MCP
adapter see the same label `kc` shows in-pod. A headless session's title comes from the same derivation, keyed by the
captured Claude sessionId — transcript-driven and kind-agnostic.

## The lock rule (WK-08)

A derivation is transcript file I/O and **never runs under the manager mutex or the engine lock**.
Both producers are snapshot-then-enrich: the registry/session-set read happens under the owning
lock, the lock is released, and the title (like `lastActivityAt`) is derived from that snapshot off
it. The suites enforce this structurally, not by timing: a fake `TitleDeriver` that re-enters the
manager (`TestTitleDerivedOffTheManagerMutex`) or the engine (`TestTitleDerivedOffTheEngineMutex`)
deadlocks if any caller still holds its lock — `-race` proves nothing about lock-hold duration. The
seam (`session.TitleDeriver`, injectable on both the manager and the engine) exists for those
guards and so no test ever reads a real `~/.claude`.
