package session

import (
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/tmuxtest"
)

// The tmux leaf seams below run REAL tmux (per the real-implementation testing policy): each test
// owns a throwaway server it creates through tmuxtest and tears down completely, and none of them
// ever touches a server it did not create. The seams are socket-less in production, so the tests
// drive them exactly as shipped — tmuxtest redirects them through the environment.

// TS-01-01: TmuxTarget returns the tmux exact-match target token "=" + name.
func TestTmuxTargetIsExactMatch(t *testing.T) {
	if got := TmuxTarget("claude"); got != "=claude" {
		t.Errorf("TmuxTarget(claude) = %q, want =claude", got)
	}
	if got := TmuxTarget("claude-2"); got != "=claude-2" {
		t.Errorf("TmuxTarget(claude-2) = %q, want =claude-2", got)
	}
}

// TS-01-05: TmuxSessionAlive exact-matches against a real server — with only claude-2 running, a
// liveness check for claude is false. The counterfactual is asserted on the same server so the
// property is proved against tmux's own target grammar rather than restated: the bare `-t claude`
// form DOES resolve to claude-2 there, which is precisely what TmuxTarget's `=` prefix defeats.
func TestTmuxSessionAliveExactMatch(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude-2")

	if TmuxSessionAlive("claude") {
		t.Errorf("TmuxSessionAlive(claude) = true, want false (claude absent; claude-2 must not match)")
	}
	if !TmuxSessionAlive("claude-2") {
		t.Errorf("TmuxSessionAlive(claude-2) = false, want true")
	}
	if out, err := srv.TryRun("has-session", "-t", "claude"); err != nil {
		t.Errorf("bare `has-session -t claude` = %v (%s), want a prefix match onto claude-2 — the real grammar TmuxTarget exists to disable", err, out)
	}
}

// TS-01-03: killTmuxSession("claude") with {claude, claude-2} on a real server removes only claude
// (no cross-match, direction 1). The surviving sessions are read from tmux itself, not through the
// seam under test.
func TestKillTmuxSessionDoesNotCrossMatchPrefix(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude")
	srv.NewSession("claude-2")

	if err := killTmuxSession("claude"); err != nil {
		t.Fatalf("killTmuxSession: %v", err)
	}
	if got := srv.Sessions(); len(got) != 1 || got[0] != "claude-2" {
		t.Errorf("sessions after killing claude = %v, want [claude-2] only (=claude must not cross onto claude-2)", got)
	}
}

// TS-01-04: killTmuxSession("claude") with only claude-2 running (claude ABSENT) is a no-op — the
// liveness guard exact-matches =claude (false) and the kill never fires. Real tmux is what makes the
// guard observable: `kill-session -t =claude` against an absent session exits nonzero, so an
// unguarded kill would surface here as an error rather than as nil.
func TestKillTmuxSessionAbsentTargetIsNoOp(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude-2")

	if err := killTmuxSession("claude"); err != nil {
		t.Errorf("killTmuxSession(claude) with claude absent = %v, want nil (the liveness guard short-circuits before tmux's can't-find-session exit)", err)
	}
	if got := srv.Sessions(); len(got) != 1 || got[0] != "claude-2" {
		t.Errorf("sessions after an absent-target kill = %v, want [claude-2] untouched", got)
	}
	if _, err := srv.TryRun("kill-session", "-t", "=claude"); err == nil {
		t.Errorf("`kill-session -t =claude` against an absent session succeeded, so the guard the previous assertion proves would be unobservable")
	}
}

// TS-01-09: the kill argv itself exact-matches — killTmuxSession("claude") with only claude-2 on the
// server destroys nothing (no cross-match, direction 2). The liveness guard makes that direction
// unreachable in the ordinary path, which is why the guard is forced true here: what it leaves
// unreachable is precisely the live race the `=` exists for — a session that dies between the guard's
// check and the kill, leaving a bare `kill-session -t claude` to prefix-match onto claude-2. The kill
// is real tmux; only the guard's answer is scripted, to reproduce that window deterministically.
func TestKillTmuxSessionExactMatchesWhenLivenessRaces(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude-2")

	previous := TmuxSessionAlive
	t.Cleanup(func() { TmuxSessionAlive = previous })
	TmuxSessionAlive = func(string) bool { return true } // claude died right after the check

	if err := killTmuxSession("claude"); err == nil {
		t.Errorf("killTmuxSession(claude) with claude absent = nil, want tmux's can't-find-session exit — a nil error means the target RESOLVED, and the only session to resolve onto is claude-2")
	}
	if got := srv.Sessions(); len(got) != 1 || got[0] != "claude-2" {
		t.Errorf("sessions after the raced kill = %v, want [claude-2] untouched (=claude must not cross onto claude-2)", got)
	}
}

// TS-01-06: AttachedTmuxSessions returns exactly the sessions a REAL client is attached to — not
// every session on the server.
func TestAttachedTmuxSessionsWithRealClient(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude")
	srv.NewSession("claude-2")
	srv.Attach("claude-2")

	got := AttachedTmuxSessions()
	if len(got) != 1 || !got["claude-2"] {
		t.Errorf("AttachedTmuxSessions = %v, want {claude-2} only (claude is running but unattached)", got)
	}
}

// TS-01-07: a running server with no client attached degrades to the EMPTY set (tmux list-clients
// prints nothing), which is what hides nothing from the reconnect picker.
func TestAttachedTmuxSessionsNoClients(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude")

	got := AttachedTmuxSessions()
	if got == nil || len(got) != 0 {
		t.Errorf("AttachedTmuxSessions with no client attached = %v, want a non-nil empty set", got)
	}
}

// TS-01-08: no server at all degrades to the EMPTY set rather than an error — the production
// promise that on doubt every session stays visible.
func TestAttachedTmuxSessionsNoServer(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.Kill() // no session was ever created; make "no server" explicit rather than incidental

	got := AttachedTmuxSessions()
	if got == nil || len(got) != 0 {
		t.Errorf("AttachedTmuxSessions with no server = %v, want a non-nil empty set", got)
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
