package setup

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

// tinyLockOpts is a fast, deterministic lock budget for the acquire tests: real staleness window but
// a couple of near-zero backoff retries so the loop never sleeps the production ~1.25s.
func tinyLockOpts() lockOpts {
	return lockOpts{
		stale:    10 * time.Second,
		retries:  3,
		minDelay: 1 * time.Millisecond,
		maxDelay: 5 * time.Millisecond,
	}
}

// assertNoTempLeftover fails if any atomic-write temp file (.tmp.<pid>.<rand>) survives in dir.
func assertNoTempLeftover(t *testing.T, dir string) {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), ".tmp.") {
			t.Errorf("leftover atomic-write temp file: %s", e.Name())
		}
	}
}

// TS-02-01: a fresh acquire creates the lock dir and release() rmdirs it.
func TestAcquireClaudeLockFreshAcquireAndRelease(t *testing.T) {
	lockPath := filepath.Join(t.TempDir(), ".claude.json.lock")

	release, err := acquireClaudeLock(lockPath, tinyLockOpts())
	if err != nil {
		t.Fatalf("acquire: %v", err)
	}
	if info, err := os.Stat(lockPath); err != nil || !info.IsDir() {
		t.Fatalf("lock dir not created: info=%v err=%v", info, err)
	}
	if err := release(); err != nil {
		t.Fatalf("release: %v", err)
	}
	if _, err := os.Stat(lockPath); !os.IsNotExist(err) {
		t.Errorf("release did not rmdir the lock; stat err = %v", err)
	}
}

// TS-02-02: the lock is created at the LITERAL sibling of a symlinked config path, never at the
// symlink target's .lock — the load-bearing divergence from WK-02 (matches Claude's getLockFile
// returning the literal `${e}.lock`; REQ-07). A realpath-resolved lock would not interlock with Claude.
func TestAcquireClaudeLockLiteralPathUnderSymlinkedConfig(t *testing.T) {
	home := t.TempDir()
	realDir := t.TempDir()
	realConfig := filepath.Join(realDir, "real.json")
	if err := os.WriteFile(realConfig, []byte("{}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	config := filepath.Join(home, ".claude.json")
	if err := os.Symlink(realConfig, config); err != nil {
		t.Fatal(err)
	}
	lockPath := config + claudeLockSuffix // the literal sibling of the symlink

	release, err := acquireClaudeLock(lockPath, tinyLockOpts())
	if err != nil {
		t.Fatalf("acquire: %v", err)
	}
	defer release()

	if info, err := os.Stat(lockPath); err != nil || !info.IsDir() {
		t.Fatalf("literal lock dir missing at %q: info=%v err=%v", lockPath, info, err)
	}
	if _, err := os.Stat(realConfig + claudeLockSuffix); !os.IsNotExist(err) {
		t.Errorf("a realpath-resolved lock dir must NOT exist at %q; stat err = %v",
			realConfig+claudeLockSuffix, err)
	}
}

// TS-02-03: a fresh (mtime=now) held lock is not stolen — the worker retries the tiny budget, then
// fails contended, and the peer's lock dir is untouched (same identity/mtime).
func TestAcquireClaudeLockHeldFreshRetriesThenFailsWithoutStealing(t *testing.T) {
	lockPath := filepath.Join(t.TempDir(), ".claude.json.lock")
	if err := os.Mkdir(lockPath, 0o700); err != nil {
		t.Fatal(err)
	}
	before, err := os.Stat(lockPath)
	if err != nil {
		t.Fatal(err)
	}

	release, err := acquireClaudeLock(lockPath, tinyLockOpts())
	if err == nil {
		release()
		t.Fatalf("acquire should fail on a fresh held lock")
	}
	if !errors.Is(err, errClaudeLockContended) {
		t.Errorf("err = %v, want errClaudeLockContended", err)
	}
	after, err := os.Stat(lockPath)
	if err != nil {
		t.Fatalf("peer lock dir was stolen (removed): %v", err)
	}
	if !after.ModTime().Equal(before.ModTime()) {
		t.Errorf("peer lock mtime changed (%v -> %v): the live lock was stolen/recreated",
			before.ModTime(), after.ModTime())
	}
}

// TS-02-04: a stale lock (mtime backdated past the staleness window) is taken over with a single
// rmdir + re-mkdir; acquire succeeds and the lock dir is fresh again.
func TestAcquireClaudeLockStaleTakenOver(t *testing.T) {
	lockPath := filepath.Join(t.TempDir(), ".claude.json.lock")
	if err := os.Mkdir(lockPath, 0o700); err != nil {
		t.Fatal(err)
	}
	opts := tinyLockOpts()
	old := time.Now().Add(-2 * opts.stale)
	if err := os.Chtimes(lockPath, old, old); err != nil {
		t.Fatal(err)
	}

	release, err := acquireClaudeLock(lockPath, opts)
	if err != nil {
		t.Fatalf("acquire should take over a stale lock: %v", err)
	}
	defer release()
	info, err := os.Stat(lockPath)
	if err != nil {
		t.Fatalf("lock dir missing after takeover: %v", err)
	}
	if lockStale(info, opts.stale) {
		t.Errorf("lock dir still stale after takeover: mtime %v", info.ModTime())
	}
}

// TS-02-05: if a peer re-creates a FRESH lock dir between the stale rmdir and the re-mkdir (driven by
// the test-only staleRemoveHook), the re-mkdir EEXISTs → the takeover race is lost → contended (the
// takeover is one-shot, never a loop, and the peer's fresh lock is not stolen).
func TestAcquireClaudeLockTakeoverRaceLoses(t *testing.T) {
	lockPath := filepath.Join(t.TempDir(), ".claude.json.lock")
	if err := os.Mkdir(lockPath, 0o700); err != nil {
		t.Fatal(err)
	}
	opts := tinyLockOpts()
	old := time.Now().Add(-2 * opts.stale)
	if err := os.Chtimes(lockPath, old, old); err != nil {
		t.Fatal(err)
	}
	hookRuns := 0
	opts.staleRemoveHook = func() {
		hookRuns++
		if err := os.Mkdir(lockPath, 0o700); err != nil {
			t.Errorf("peer re-mkdir in hook: %v", err)
		}
	}

	release, err := acquireClaudeLock(lockPath, opts)
	if err == nil {
		release()
		t.Fatalf("acquire should lose the takeover race")
	}
	if !errors.Is(err, errClaudeLockContended) {
		t.Errorf("err = %v, want errClaudeLockContended", err)
	}
	if hookRuns != 1 {
		t.Errorf("stale takeover attempted %d times, want exactly 1 (one-shot)", hookRuns)
	}
	if _, err := os.Stat(lockPath); err != nil {
		t.Errorf("peer's fresh lock dir was stolen: %v", err)
	}
}

// TS-03-01: atomicWriteJSON writes valid indented JSON + trailing newline at mode 0600 and leaves no
// .tmp* behind.
func TestAtomicWriteJSONNoTempLeftoverMode0600(t *testing.T) {
	dir := t.TempDir()
	target := filepath.Join(dir, ".claude.json")

	if err := atomicWriteJSON(target, map[string]any{"b": float64(2), "a": float64(1)}, 0o600); err != nil {
		t.Fatalf("atomicWriteJSON: %v", err)
	}
	got, err := os.ReadFile(target)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.HasSuffix(got, []byte("\n")) {
		t.Errorf("output missing trailing newline: %q", got)
	}
	var back map[string]any
	if err := json.Unmarshal(got, &back); err != nil {
		t.Fatalf("output not valid JSON: %v (%q)", err, got)
	}
	info, err := os.Stat(target)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Errorf("mode = %v, want 0600", info.Mode().Perm())
	}
	assertNoTempLeftover(t, dir)
}

// TS-03-02: writing through a one-level symlink updates the REAL target, preserves the symlink (not
// replaced by a regular file), and creates the temp in the real target's dir (no leftover either side).
func TestAtomicWriteJSONWritesThroughSymlink(t *testing.T) {
	linkDir := t.TempDir()
	realDir := t.TempDir()
	realTarget := filepath.Join(realDir, "real.json")
	if err := os.WriteFile(realTarget, []byte("{}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(linkDir, ".claude.json")
	if err := os.Symlink(realTarget, link); err != nil {
		t.Fatal(err)
	}

	if err := atomicWriteJSON(link, map[string]any{"k": "v"}, 0o600); err != nil {
		t.Fatalf("atomicWriteJSON: %v", err)
	}
	if got := readJSON(t, realTarget); got["k"] != "v" {
		t.Errorf("real target not updated through the symlink: %v", got)
	}
	info, err := os.Lstat(link)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode()&os.ModeSymlink == 0 {
		t.Errorf("symlink was replaced by a regular file: mode %v", info.Mode())
	}
	assertNoTempLeftover(t, realDir)
	assertNoTempLeftover(t, linkDir)
}

// TS-03-03: the primitive's mode is caller-configurable (0644 for settings.json).
func TestAtomicWriteJSONConfigurableMode(t *testing.T) {
	dir := t.TempDir()
	target := filepath.Join(dir, "settings.json")
	if err := atomicWriteJSON(target, map[string]any{"x": float64(1)}, 0o644); err != nil {
		t.Fatalf("atomicWriteJSON: %v", err)
	}
	info, err := os.Stat(target)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o644 {
		t.Errorf("mode = %v, want 0644", info.Mode().Perm())
	}
}

// TS-04-04: a corrupt existing ~/.claude.json makes SeedLauncherConfig skip the write WITHOUT
// truncating (bytes byte-for-byte unchanged), never rewriting from {}, with no fatal error and no
// .tmp/.lock leftover.
func TestSeedLauncherConfigCorruptSkipsWithoutTruncation(t *testing.T) {
	home := t.TempDir()
	path := filepath.Join(home, ".claude.json")
	corrupt := []byte("{ this is not valid json ")
	if err := os.WriteFile(path, corrupt, 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})

	SeedLauncherConfig(cfg) // void/best-effort: must not panic or fail the caller

	after, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(after, corrupt) {
		t.Errorf("corrupt file was modified:\n--- before ---\n%q\n--- after ---\n%q", corrupt, after)
	}
	assertNoTempLeftover(t, home)
	if _, err := os.Stat(path + claudeLockSuffix); !os.IsNotExist(err) {
		t.Errorf("lock dir leftover after best-effort skip; stat err = %v", err)
	}
}

// TS-04-05: SeedProjectTrust (the per-launch site) shares the same corrupt/skip best-effort arm —
// proving both write sites route through mergeClaudeConfig.
func TestSeedProjectTrustCorruptSkipsWithoutTruncation(t *testing.T) {
	home := t.TempDir()
	path := filepath.Join(home, ".claude.json")
	corrupt := []byte("not json at all")
	if err := os.WriteFile(path, corrupt, 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})

	SeedProjectTrust(cfg, "/home/me")

	after, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(after, corrupt) {
		t.Errorf("corrupt file was modified:\n--- before ---\n%q\n--- after ---\n%q", corrupt, after)
	}
	assertNoTempLeftover(t, home)
}

// TS-04-06: a live (fresh) held lock that is never released drives mergeClaudeConfig to exhaust its
// (tiny, threaded) retry budget, skip the write, not steal the live lock, and return without a fatal
// error. Driving mergeClaudeConfig directly lets the test pass a tiny lockOpts (no ~1.25s of real
// backoff, no shared mutable global).
func TestMergeClaudeConfigContentionExhaustionSkips(t *testing.T) {
	home := t.TempDir()
	path := filepath.Join(home, ".claude.json")
	seed := []byte(`{"customKey":"keep-me"}` + "\n")
	if err := os.WriteFile(path, seed, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(path+claudeLockSuffix, 0o700); err != nil { // a peer holds the fresh lock
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	tiny := lockOpts{stale: 10 * time.Second, retries: 2, minDelay: 1 * time.Millisecond, maxDelay: 2 * time.Millisecond}

	mutated := false
	mergeClaudeConfig(cfg, tiny, func(map[string]any) { mutated = true })

	if mutated {
		t.Errorf("mutate ran under contention; the write should have been skipped before mutate")
	}
	after, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(after, seed) {
		t.Errorf("file changed under contention: %q", after)
	}
	if _, err := os.Stat(path + claudeLockSuffix); err != nil {
		t.Errorf("peer lock dir removed under contention (stolen): %v", err)
	}
	assertNoTempLeftover(t, home)
}

// TS-05-02: writeClaudeSettings regenerates settings from scratch on a corrupt (unparseable) existing
// file (permissive read) — contrasting the ~/.claude.json skip-on-corrupt arm — keeping mode 0644.
func TestWriteClaudeSettingsRegeneratesOnCorrupt(t *testing.T) {
	home := t.TempDir()
	claudeDir := filepath.Join(home, ".claude")
	if err := os.MkdirAll(claudeDir, 0o755); err != nil {
		t.Fatal(err)
	}
	settingsPath := filepath.Join(claudeDir, "settings.json")
	if err := os.WriteFile(settingsPath, []byte("}{ not json"), 0o644); err != nil {
		t.Fatal(err)
	}
	hookPath := filepath.Join(claudeDir, "kubecoder", "record_session.sh")
	activityPath := filepath.Join(claudeDir, "kubecoder", "signal_activity.sh")

	if err := writeClaudeSettings(settingsPath, hookPath, activityPath); err != nil {
		t.Fatalf("writeClaudeSettings: %v", err)
	}
	data := readJSON(t, settingsPath)
	if data["skipDangerousModePermissionPrompt"] != true {
		t.Errorf("flag missing after regenerate: %v", data)
	}
	if _, ok := data["hooks"].(map[string]any)["SessionStart"]; !ok {
		t.Errorf("SessionStart hook missing after regenerate: %v", data)
	}
	info, err := os.Stat(settingsPath)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o644 {
		t.Errorf("settings mode = %v, want 0644", info.Mode().Perm())
	}
}

// TS-05-03: settings.json is written even while the ~/.claude.json lock dir is held (as if Claude
// holds it) — proving settings.json is NOT gated on the Claude lock (D138 scope: lock is
// ~/.claude.json-only).
func TestWriteClaudeSettingsNotGatedByClaudeLock(t *testing.T) {
	home := t.TempDir()
	claudeDir := filepath.Join(home, ".claude")
	if err := os.MkdirAll(claudeDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(home, ".claude.json.lock"), 0o700); err != nil {
		t.Fatal(err)
	}
	settingsPath := filepath.Join(claudeDir, "settings.json")
	hookPath := filepath.Join(claudeDir, "kubecoder", "record_session.sh")
	activityPath := filepath.Join(claudeDir, "kubecoder", "signal_activity.sh")

	if err := writeClaudeSettings(settingsPath, hookPath, activityPath); err != nil {
		t.Fatalf("writeClaudeSettings must not be gated by the .claude.json lock: %v", err)
	}
	data := readJSON(t, settingsPath)
	if data["skipDangerousModePermissionPrompt"] != true {
		t.Errorf("settings not written while the .claude.json lock was held: %v", data)
	}
}

// TS-06-01: N goroutines concurrently seed the same ~/.claude.json. The real mkdir lock serialises the
// writers and the atomic write never tears the file: the result is valid JSON, every pre-existing key
// survives, the worker keys are applied (at least one seed landed), and no .tmp*/.lock leaks. Runs
// clean under -race (the goroutines only read the threaded defaultLockOpts, never mutate it).
func TestConcurrentSeedLauncherConfig(t *testing.T) {
	home := t.TempDir()
	path := filepath.Join(home, ".claude.json")
	seed := `{"customKey":"keep-me","projects":{"/pre":{"hasTrustDialogAccepted":true}},` +
		`"mcpServers":{"operator-server":{"type":"stdio","command":"foo"}}}`
	if err := os.WriteFile(path, []byte(seed), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})

	const n = 8
	var wg sync.WaitGroup
	wg.Add(n)
	for i := 0; i < n; i++ {
		go func() {
			defer wg.Done()
			SeedLauncherConfig(cfg)
		}()
	}
	wg.Wait()

	data := readJSON(t, path)
	if data["customKey"] != "keep-me" {
		t.Errorf("customKey not preserved: %v", data["customKey"])
	}
	projects, ok := data["projects"].(map[string]any)
	if !ok || projects["/pre"] == nil {
		t.Errorf("pre-existing project not preserved: %v", data["projects"])
	}
	servers, ok := data["mcpServers"].(map[string]any)
	if !ok || servers["operator-server"] == nil {
		t.Errorf("operator mcpServers entry not preserved: %v", data["mcpServers"])
	}
	if data["hasCompletedOnboarding"] != true {
		t.Errorf("no seed applied a worker key: %v", data["hasCompletedOnboarding"])
	}
	if servers["kubecoder-worker"] == nil {
		t.Errorf("worker mcpServers entry missing after concurrent seeds: %v", servers)
	}
	assertNoTempLeftover(t, home)
	if _, err := os.Stat(path + claudeLockSuffix); !os.IsNotExist(err) {
		t.Errorf("lock dir leftover after concurrent seeds; stat err = %v", err)
	}
}
