package setup

// claudeconfig.go holds the ~/.claude.json write discipline (D138): a mkdir directory lock that
// interoperates with Claude Code's own proper-lockfile on the shared home, a shared unlocked
// atomic-write primitive, and the best-effort locked-merge wrapper both worker write sites go
// through. The lock identity + parameters below encode an UNDOCUMENTED Claude Code internal, verified
// by disassembling the installed binary (v2.1.201) — every constant carries a re-verify-on-upgrade
// note. See docs/setup/claude-json-write-discipline.md.

import (
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
)

const (
	// claudeConfigName is the shared-home config filename Claude Code reads and writes. Its path is
	// join(CLAUDE_CONFIG_DIR||homedir(), ".claude.json"); CLAUDE_CONFIG_DIR is unset across
	// controller/worker and HOME == cfg.Home, so filepath.Join(cfg.Home, claudeConfigName) is
	// byte-identical to Claude's path. Undocumented Claude Code internal, validated against v2.1.201
	// — re-verify on a Claude Code upgrade.
	claudeConfigName = ".claude.json"
	// claudeLockSuffix is the proper-lockfile directory-lock suffix Claude Code appends to the
	// LITERAL config path: its getLockFile returns `${configpath}.lock` (never a realpath-resolved
	// path), so the on-disk lock dir is the literal sibling of the config path and the worker must
	// mkdir-lock that identical literal path to interlock. Undocumented Claude Code internal,
	// validated against v2.1.201 — re-verify on a Claude Code upgrade.
	claudeLockSuffix = ".lock"
	// claudeConfigMode is the file mode Claude Code writes ~/.claude.json with (0600; the binary uses
	// mode:384). The worker matches it so the file's permissions never flap on the shared home.
	// Undocumented Claude Code internal, validated against v2.1.201 — re-verify on a Claude Code
	// upgrade.
	claudeConfigMode = 0o600
	// claudeLockStale is proper-lockfile's staleness window for the config lock (Claude's default
	// stale:10000ms). A lock dir is stale iff its mtime < now - claudeLockStale. Undocumented Claude
	// Code internal, validated against v2.1.201 — re-verify on a Claude Code upgrade.
	claudeLockStale = 10 * time.Second
)

// lockOpts tunes acquireClaudeLock. It is a THREADED parameter, never a mutable package global:
// production callers pass defaultLockOpts and the contention test passes a tiny budget, so
// mergeClaudeConfig stays race-proof under concurrent seeds (the goroutines only read a value they
// were handed).
type lockOpts struct {
	// stale is the staleness window; a lock dir older than this is taken over.
	stale time.Duration
	// retries is the number of backoff+retry attempts AFTER the first mkdir (Claude uses 0; the
	// worker is the retrying side).
	retries int
	// minDelay is the first backoff; maxDelay caps the exponential min(maxDelay, minDelay<<attempt).
	minDelay time.Duration
	maxDelay time.Duration
	// staleRemoveHook, nil in production, runs between the stale rmdir and the single re-mkdir so a
	// test can deterministically recreate the lock dir and drive the takeover-race-loses arm.
	staleRemoveHook func()
}

// defaultLockOpts is the production lock budget: Claude's 10s staleness plus the worker's retry
// posture. Claude acquires with retries:0 (and silently drops its write on ELOCKED), so the worker is
// the retrying side — retries:5, ~50-500ms exponential, sub-second total. It is only ever READ (tests
// thread their own opts through mergeClaudeConfig), so it carries no bleed-across-tests hazard.
var defaultLockOpts = lockOpts{
	stale:    claudeLockStale,
	retries:  5,
	minDelay: 50 * time.Millisecond,
	maxDelay: 500 * time.Millisecond,
}

// errClaudeLockContended is the sentinel acquireClaudeLock returns when the lock is held by a live
// peer and the retry budget is exhausted (or a takeover race is lost). mergeClaudeConfig logs it and
// skips the write — Claude's mirror-side posture is the same (retries:0 → ELOCKED → silently drop),
// and a lost worker seed self-heals on the next start/launch, so best-effort is safe.
var errClaudeLockContended = errors.New("~/.claude.json lock contended")

// acquireClaudeLock acquires Claude Code's proper-lockfile directory lock by atomic mkdir of the
// LITERAL lockPath — never a realpath-resolved one (Claude's getLockFile returns the literal
// `${config}.lock`, so a resolved path would mkdir a different dir than Claude and defeat the
// interlock; REQ-07). Staleness is judged by the lock-dir mtime (stale iff mtime < now - opts.stale);
// a stale lock is taken over with a single rmdir + re-mkdir (a re-EEXIST means a peer won the takeover
// race → contended, not a loop, matching Claude's stale:0 recursion). The worker is the retrying side:
// on a live-peer collision it backs off exponentially and retries up to opts.retries times, then
// returns errClaudeLockContended. The returned release rmdirs the lock dir.
func acquireClaudeLock(lockPath string, opts lockOpts) (release func() error, err error) {
	for attempt := 0; ; attempt++ {
		mkErr := os.Mkdir(lockPath, 0o700)
		if mkErr == nil {
			return newLockRelease(lockPath), nil
		}
		if !errors.Is(mkErr, os.ErrExist) {
			// Unexpected I/O (e.g. a missing parent) — surface it; the merge wrapper skips.
			return nil, mkErr
		}

		// The lock dir exists: take it over iff it is stale (a live peer's lock is never stolen).
		if info, statErr := os.Stat(lockPath); statErr == nil && lockStale(info, opts.stale) {
			if rmErr := os.Remove(lockPath); rmErr != nil && !errors.Is(rmErr, os.ErrNotExist) {
				return nil, rmErr
			}
			if opts.staleRemoveHook != nil {
				opts.staleRemoveHook()
			}
			reErr := os.Mkdir(lockPath, 0o700)
			if reErr == nil {
				return newLockRelease(lockPath), nil
			}
			if !errors.Is(reErr, os.ErrExist) {
				return nil, reErr
			}
			// A peer won the takeover race → contended; fall through to backoff/exhaustion.
		}

		if attempt >= opts.retries {
			return nil, errClaudeLockContended
		}
		time.Sleep(backoffDelay(opts, attempt))
	}
}

// newLockRelease builds the release closure for an acquired lock: it rmdirs the lock dir.
func newLockRelease(lockPath string) func() error {
	return func() error { return os.Remove(lockPath) }
}

// lockStale reports whether a lock dir is stale (its mtime is older than now - stale), matching
// proper-lockfile's `mtime.getTime() < Date.now() - stale`.
func lockStale(info os.FileInfo, stale time.Duration) bool {
	return info.ModTime().Before(time.Now().Add(-stale))
}

// backoffDelay is the exponential backoff for attempt: min(maxDelay, minDelay<<attempt), guarding the
// shift against overflow.
func backoffDelay(opts lockOpts, attempt int) time.Duration {
	d := opts.minDelay << attempt
	if d <= 0 || d > opts.maxDelay {
		return opts.maxDelay
	}
	return d
}

// atomicWriteJSON marshals data (indent + trailing newline, matching the old writeJSONObject byte
// shape so the idempotence goldens hold) and writes it atomically to target. It resolves a one-level
// symlink and writes THROUGH it (so the symlink survives and Claude's realpath identity is preserved),
// creates a unique temp file .tmp.<pid>.<rand> in the SAME dir as the resolved target (never a
// cross-device rename), fsyncs the fd before close, chmods to perm (umask-independent), then renames
// onto the resolved target (the rename bumps mtime, which is how Claude reloads). The temp is removed
// on any error. This is the shared UNLOCKED primitive: the locked ~/.claude.json writer and the
// unlocked settings.json writer both call it (settings.json passes 0644 and holds no lock — D138).
func atomicWriteJSON(target string, data map[string]any, perm os.FileMode) error {
	out, err := json.MarshalIndent(data, "", "  ")
	if err != nil {
		return err
	}
	out = append(out, '\n')

	writeTarget := resolveSymlink(target)
	dir := filepath.Dir(writeTarget)
	tmp, err := os.CreateTemp(dir, fmt.Sprintf(".tmp.%d.*", os.Getpid()))
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	if err := writeTempFile(tmp, out, perm); err != nil {
		_ = os.Remove(tmpName)
		return err
	}
	if err := os.Rename(tmpName, writeTarget); err != nil {
		_ = os.Remove(tmpName)
		return err
	}
	return nil
}

// resolveSymlink resolves one level of symlink on target (Claude writes THROUGH a one-level symlink):
// a symlink returns its resolved target (relative links resolved against the link's dir); a regular or
// absent file returns target unchanged (os.Readlink errors on a non-symlink).
func resolveSymlink(target string) string {
	link, err := os.Readlink(target)
	if err != nil {
		return target
	}
	if filepath.IsAbs(link) {
		return link
	}
	return filepath.Join(filepath.Dir(target), link)
}

// writeTempFile writes out to tmp, fsyncs the fd before close, and chmods to perm, closing the file
// exactly once. The caller removes the temp on any error.
func writeTempFile(tmp *os.File, out []byte, perm os.FileMode) error {
	if _, err := tmp.Write(out); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Chmod(perm); err != nil {
		tmp.Close()
		return err
	}
	return tmp.Close()
}

// mergeClaudeConfig is the reusable BEST-EFFORT locked-atomic merge wrapper both ~/.claude.json write
// sites go through (D138). It computes nothing under the lock beyond one re-read + mutate + atomic
// write: acquire the literal-path lock (contention exhaustion → log at error and return WITHOUT
// writing, never stealing a live lock), defer-release it (rmdir; a rmdir failure is logged non-fatal),
// re-read the current file under the lock (absent → a fresh {}; a parse error or other read error →
// log at error and SKIP, leaving the bytes intact — NEVER rewrite from {}), apply the site-specific
// mutate, then atomically write at 0600. Every arm is best-effort: a ~/.claude.json seed failure NEVER
// gates /readyz and NEVER fails a launch, because the merge is idempotent and self-heals next
// start/launch. opts is threaded (defaultLockOpts in production) so there is no shared mutable state.
func mergeClaudeConfig(cfg *config.Config, opts lockOpts, mutate func(map[string]any)) {
	path := filepath.Join(cfg.Home, claudeConfigName)
	lockPath := path + claudeLockSuffix

	release, err := acquireClaudeLock(lockPath, opts)
	if err != nil {
		slog.Error("could not acquire ~/.claude.json lock; skipping seed", "path", path, "error", err)
		return
	}
	defer func() {
		if relErr := release(); relErr != nil {
			slog.Warn("failed to release ~/.claude.json lock", "lock", lockPath, "error", relErr)
		}
	}()

	data := map[string]any{}
	if b, readErr := os.ReadFile(path); readErr != nil {
		if !errors.Is(readErr, os.ErrNotExist) {
			slog.Error("could not read ~/.claude.json; skipping seed", "path", path, "error", readErr)
			return
		}
		// Absent → create fresh from the seed keys.
	} else if jsonErr := json.Unmarshal(b, &data); jsonErr != nil || data == nil {
		slog.Error("~/.claude.json is corrupt; skipping seed without truncating", "path", path, "error", jsonErr)
		return
	}

	mutate(data)

	if err := atomicWriteJSON(path, data, claudeConfigMode); err != nil {
		slog.Error("could not write ~/.claude.json; skipping seed", "path", path, "error", err)
		return
	}
	slog.Info("seeded ~/.claude.json", "path", path)
}
