package session

import (
	"testing"
)

// TS-01-01: TmuxTarget returns the tmux exact-match target token "=" + name.
func TestTmuxTargetIsExactMatch(t *testing.T) {
	if got := TmuxTarget("claude"); got != "=claude" {
		t.Errorf("TmuxTarget(claude) = %q, want =claude", got)
	}
	if got := TmuxTarget("claude-2"); got != "=claude-2" {
		t.Errorf("TmuxTarget(claude-2) = %q, want =claude-2", got)
	}
}

// fakeTmux is a shared in-memory tmux alive-set the three leaf seams read/mutate. has-session
// and kill-session both EXACT-match the `=name` target so the fake reproduces tmux's exact-match
// semantics (a `=claude` op never matches `claude-2`).
type fakeTmux struct {
	alive    map[string]bool
	killArgv [][]string
}

func newFakeTmux(names ...string) *fakeTmux {
	f := &fakeTmux{alive: map[string]bool{}}
	for _, n := range names {
		f.alive[n] = true
	}
	return f
}

// install points BOTH the TmuxSessionAlive package var (killTmuxSession's own liveness guard)
// and the runTmux seam (the kill) at this fake, restoring the originals when the test ends.
func (f *fakeTmux) install(t *testing.T) {
	t.Helper()
	origAlive := TmuxSessionAlive
	origRun := runTmux
	t.Cleanup(func() {
		TmuxSessionAlive = origAlive
		runTmux = origRun
	})
	TmuxSessionAlive = func(name string) bool {
		// Exact-match: has-session -t =name matches only the session named exactly name.
		return f.alive[name]
	}
	runTmux = func(args ...string) error {
		f.killArgv = append(f.killArgv, args)
		// Reproduce `kill-session -t =name`: remove only the exactly-targeted session.
		if len(args) == 3 && args[0] == "kill-session" && args[1] == "-t" {
			name, ok := exactTargetName(args[2])
			if ok {
				delete(f.alive, name)
			}
		}
		return nil
	}
}

// exactTargetName strips the `=` exact-match prefix from a tmux target, reporting whether it was
// an exact-match token (the only form the kill seam should ever emit).
func exactTargetName(target string) (string, bool) {
	if len(target) > 0 && target[0] == '=' {
		return target[1:], true
	}
	return target, false
}

// TS-01-02: killTmuxSession sends the exact-match kill argv [kill-session -t =claude].
func TestKillTmuxSessionExactMatchArgv(t *testing.T) {
	f := newFakeTmux("claude")
	f.install(t)

	if err := killTmuxSession("claude"); err != nil {
		t.Fatalf("killTmuxSession: %v", err)
	}
	if len(f.killArgv) != 1 {
		t.Fatalf("kill argv calls = %d, want 1", len(f.killArgv))
	}
	got := f.killArgv[0]
	want := []string{"kill-session", "-t", "=claude"}
	if len(got) != len(want) {
		t.Fatalf("kill argv = %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("kill argv = %v, want %v", got, want)
		}
	}
}

// TS-01-03: killTmuxSession("claude") with {claude, claude-2} alive removes only claude (no
// cross-match, direction 1).
func TestKillTmuxSessionDoesNotCrossMatchPrefix(t *testing.T) {
	f := newFakeTmux("claude", "claude-2")
	f.install(t)

	if err := killTmuxSession("claude"); err != nil {
		t.Fatalf("killTmuxSession: %v", err)
	}
	if f.alive["claude"] {
		t.Errorf("claude should have been killed")
	}
	if !f.alive["claude-2"] {
		t.Errorf("claude-2 must remain alive (no cross-match on kill)")
	}
}

// TS-01-04: killTmuxSession("claude") with only claude-2 alive (claude ABSENT) is a no-op — the
// liveness guard exact-matches =claude (false), the kill never fires, claude-2 untouched
// (no cross-match, direction 2).
func TestKillTmuxSessionAbsentTargetIsNoOp(t *testing.T) {
	f := newFakeTmux("claude-2")
	f.install(t)

	if err := killTmuxSession("claude"); err != nil {
		t.Fatalf("killTmuxSession: %v", err)
	}
	if len(f.killArgv) != 0 {
		t.Errorf("kill argv = %v, want none (absent target guarded by liveness)", f.killArgv)
	}
	if !f.alive["claude-2"] {
		t.Errorf("claude-2 must remain alive (absent-target kill must not match it)")
	}
}

// TS-01-05: TmuxSessionAlive("claude") with only claude-2 alive returns false (has-session
// exact-matches =claude, does not match claude-2).
func TestTmuxSessionAliveExactMatch(t *testing.T) {
	f := newFakeTmux("claude-2")
	f.install(t)

	if TmuxSessionAlive("claude") {
		t.Errorf("TmuxSessionAlive(claude) = true, want false (claude absent; claude-2 must not match)")
	}
	if !TmuxSessionAlive("claude-2") {
		t.Errorf("TmuxSessionAlive(claude-2) = false, want true")
	}
}

// parseAttachedClients (the attach detection behind AttachedTmuxSessions, the single home both the
// daemon and `kc session` read) parses one attached session name per line, trimming whitespace,
// skipping blank and trailing lines, and deduping the same name across client rows.
func TestParseAttachedClients(t *testing.T) {
	got := parseAttachedClients("claude\n\n  \nclaude-2\nclaude-2\n")
	if len(got) != 2 || !got["claude"] || !got["claude-2"] {
		t.Fatalf("parseAttachedClients = %v, want {claude, claude-2} (blanks skipped, deduped)", got)
	}
	if got[""] {
		t.Errorf("parseAttachedClients kept an empty name: %v", got)
	}
	if empty := parseAttachedClients(""); empty == nil || len(empty) != 0 {
		t.Errorf("parseAttachedClients(\"\") = %v, want a non-nil empty set", empty)
	}
}
