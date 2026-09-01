# The ~/.claude.json write discipline

`~/.claude.json` is a **shared-home** file that Claude Code and every env's worker all write (it
carries the operator's MCP config, per-project trust flags, and Claude's own onboarding/startup
state). A naive read-modify-write would tear it or clobber keys another writer owns. The worker
therefore routes **both** its write sites — `SeedLauncherConfig` (setup) and `SeedProjectTrust`
(launch) — through one reusable **locked, atomic, merge-preserving** helper (`mergeClaudeConfig`,
`internal/setup/claudeconfig.go`) that **interoperates with Claude Code's own directory lock** (D138).

## Why a shared lock, not our own

Claude Code only honours a lock it recognises: a `proper-lockfile` **directory lock on the config
path**. A `flock`/`O_EXCL` on some other path would not interlock. So the worker matches Claude's lock
identity and parameters exactly, holds it briefly, and does an atomic read-modify-write inside it.

## The lock (interop contract)

- **Literal-path lock, no realpath.** Acquire by atomic `os.Mkdir` of
  `filepath.Join(cfg.Home, ".claude.json") + ".lock"` — the **literal** sibling of the config path,
  with **no** `EvalSymlinks`/realpath on the lock path. Claude's `getLockFile` returns the literal
  `` `${configpath}.lock` ``, so the on-disk lock dir is the literal sibling; a realpath-resolved lock
  path would `mkdir` a *different* directory than Claude whenever the config path (or a parent) is a
  symlink → zero interlock. This is a deliberate divergence from the original brief's "realpath-
  resolved" wording, backed by v2.1.201 disassembly. (`realpath:true` in `proper-lockfile` only affects
  its *in-process* dedup key; it never moves the on-disk lock dir.)
- **Staleness by lock-dir mtime.** A lock dir is stale iff its `mtime < now − 10s`. On a stale lock the
  worker `rmdir`s it then re-`mkdir`s **once**; if that re-`mkdir` also `EEXIST`s, a peer won the
  takeover race → treat as contended (the takeover is one-shot, never a loop, matching Claude's
  `stale:0` recursion).
- **The worker is the retrying side.** Claude acquires with `retries:0` and silently drops its write on
  `ELOCKED` (logged only as `Failed to save config with lock`). So the worker retries on contention:
  ~5 attempts, ~50–500 ms exponential backoff, sub-second total.
- **Hold the lock across exactly one re-read + merge + atomic write** — no other I/O, network, or
  waiting under the lock. The worker's keys are computed *before* acquiring; the hold is sub-millisecond.
- **No background mtime-"updater" goroutine.** The worker holds for sub-ms « the 10 s window, so its
  lock-dir mtime never goes stale under a peer's check.

## The merge (don't clobber)

Re-read the current file **inside** the lock and splice in only the worker-owned keys —
`hasCompletedOnboarding`, `theme` (default-only), `numStartups` (bumped to ≥1), the
`mcpServers["kubecoder-worker"]` entry, and `projects[cwd]` trust flags. `projects` and every key the
worker does not own survive untouched (the `map[string]any` merge-site rule; see
[../code-style.md](../code-style.md)). Every worker mutation is byte-identical per pod/cwd, so the
merge is idempotent.

## The atomic write

Marshal (indent + trailing newline), resolve **one level** of symlink and write **through** it
(`os.Readlink`; a regular/absent file writes the target as-is), create a temp `.tmp.<pid>.<rand>` in
the **same directory** as the resolved target, `fsync` the fd before close, `chmod` to **0600**, then
`os.Rename` onto the resolved target. The same-dir temp guarantees the rename never crosses a device;
the rename bumps mtime, which is how Claude notices the change and reloads. On any error the temp is
removed. This `atomicWriteJSON` primitive is **shared, unlocked**: `settings.json` and the
managed settings beside the preamble both use it too (at 0644), and neither is lock-gated — for
`settings.json`, see below.

## Failure posture — always best-effort

A `~/.claude.json` seed failure **never** gates `/readyz` and **never** fails a launch, for **both**
sites (`SeedLauncherConfig` runs inside the gating setup step; `SeedProjectTrust` runs on every
launch). Both seed functions are `void`; the helper logs and skips:

- **Contention exhausted** → log at error, skip the write (never steal a live lock).
- **Corrupt existing file** (parse error under the lock) → log at error, **skip the write, leave the
  bytes intact**, never rewrite from `{}`. An **empty (0-byte) file** parses as an error, so it takes
  this same skip-not-clobber arm (only a *genuinely absent* file is created fresh) — the worker's own
  atomic write can never leave a 0-byte file, and Claude self-heals an empty config from its own cache.
- **Genuinely missing file** → created fresh from the seed keys.

Rationale: `~/.claude.json` is shared across all envs; hard-failing on its corruption or a transient
lock collision would brick every env. Best-effort keeps the pod reachable so the operator can repair
the shared file, and every worker mutation is idempotent — a skipped seed self-heals on the next
start/launch.

## `settings.json` is deliberately NOT lock-gated (D138 scope)

Claude Code holds **no** counterparty lock on `~/.claude/settings.json`, so `writeClaudeSettings` must
**not** acquire the Claude lock. It routes through the same **unlocked** `atomicWriteJSON` primitive
(at 0644) and keeps a **permissive read**: a parse error simply regenerates the file from scratch,
the worker's own contribution to it being a single idempotent flag, unlike `~/.claude.json`. The interop lock is `~/.claude.json`-only.

## Accepted staleness bound (do NOT "fix" by re-adding an updater)

Because the worker runs **no** background mtime-updater, its lock's mtime is only ever "now-at-mkdir".
If a single worker `fsync`+`rename` ever stalled **> 10 s** (a pathological ZFS stall), Claude could
judge the worker's lock stale, steal it, and both sides write (a lost update), after which the worker's
deferred release would `rmdir` *Claude's* lock. This is an **accepted, contract-mandated bound**, not a
defect: Claude carries the exactly-symmetric exposure and mitigates it with its own updater, and the
worker's real hold is sub-millisecond « the 10 s window. **Re-adding a worker-side mtime-updater
goroutine — the obvious "fix" — is explicitly out of scope**; the operator's verbatim lock contract
omits it deliberately. Leave the bound as documented.

## Pinned to Claude Code v2.1.201 — re-verify on upgrade

The lock identity + parameters encode an **undocumented** Claude Code internal, verified by
disassembling the installed binary (`v2.1.201`). The named constants in `claudeconfig.go`
(`claudeConfigName`, `claudeLockSuffix`, `claudeConfigMode = 0600`, `claudeLockStale = 10s`) each carry
a re-verify-on-upgrade note. The load-bearing facts (all corroborated against the binary):

- `getLockFile` returns the literal `` `${e}.lock` `` → the literal-path lock.
- staleness predicate `mtime.getTime() < Date.now() − stale`, `stale:1e4` (10 000 ms), `retries:0`.
- `stale:0` recursion returns `ELOCKED` without looping → the one-shot takeover.
- atomic write: temp `.tmp.<pid>.<rand>`, `fsync` before close, `mode:384` (0600), rename, write
  through a one-level symlink.
- Managed-memory dir `/etc/claude-code` (see
  [claude-md-template.md](claude-md-template.md)).

A Claude upgrade that changes the lock convention silently breaks the interlock; the constant doc notes
are the tripwire. The live worker-vs-Claude runtime interlock is not sandbox-observable (the
disassembly **is** the interlock probe) and is a deploy-owed check.
