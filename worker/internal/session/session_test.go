package session

import (
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/tmuxtest"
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

// TS-01-10: listTmuxClients returns one row per REAL attached client, carrying the three fields the
// phantom-attach reaper needs — the client process's pid, the tmux client name it is addressed by,
// and the session it is on — each checked against what tmux itself reports.
func TestListTmuxClientsWithRealClient(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude")
	srv.NewSession("claude-2")
	srv.Attach("claude-2")

	got, err := listTmuxClients()
	if err != nil {
		t.Fatalf("listTmuxClients: %v", err)
	}
	if len(got) != 1 {
		t.Fatalf("listTmuxClients = %+v, want exactly the one attached client", got)
	}
	if want := strings.TrimSpace(srv.Run("list-clients", "-F", "#{client_pid}")); strconv.Itoa(got[0].pid) != want {
		t.Errorf("client pid = %d, want %s (tmux's own #{client_pid})", got[0].pid, want)
	}
	if want := strings.TrimSpace(srv.Run("list-clients", "-F", "#{client_name}")); got[0].name != want {
		t.Errorf("client name = %q, want %q (tmux's own #{client_name}, the token detach-client takes)", got[0].name, want)
	}
	if got[0].session != "claude-2" {
		t.Errorf("client session = %q, want claude-2", got[0].session)
	}
}

// TS-01-11: a running server with no client attached is an EMPTY list and no error — nothing to reap
// rather than a failure to see.
func TestListTmuxClientsNoClients(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude")

	got, err := listTmuxClients()
	if err != nil {
		t.Fatalf("listTmuxClients with no client attached: %v", err)
	}
	if len(got) != 0 {
		t.Errorf("listTmuxClients with no client attached = %+v, want none", got)
	}
}

// TS-01-12: no server at all is an ERROR, the one place this query deliberately diverges from
// AttachedTmuxSessions — asserted side by side, since the reaper must detach nothing when it cannot
// see the client set while the hide filter must show every session on the same failure.
func TestListTmuxClientsNoServerErrors(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.Kill() // no session was ever created; make "no server" explicit rather than incidental

	if got, err := listTmuxClients(); err == nil {
		t.Errorf("listTmuxClients with no server = (%+v, nil), want an error — a failure to see is not evidence that no client is attached", got)
	}
	if got := AttachedTmuxSessions(); len(got) != 0 {
		t.Errorf("AttachedTmuxSessions with no server = %v, want the empty-set degradation the hide filter needs", got)
	}
}

// detachSettleTimeout bounds the wait for a detached client to drop out of `list-clients`.
// `detach-client` returns once the server has QUEUED the detach message to the target client; the
// client only leaves the server's list once it has received that message and disconnected, and the
// server notices — so the deadline is a poll bound for that async settle, not a fixed sleep. Modelled
// on the launcher's sessionSurvived / waitForSession poll idiom (a deadline, a sleep between checks,
// a trailing re-check).
const (
	detachSettleTimeout  = 2 * time.Second
	detachSettlePollStep = 10 * time.Millisecond
)

// TS-01-13: detachTmuxClient detaches a REAL client by its tmux client name — the reap primitive.
// The surviving client set is read from tmux itself, not through the seam under test, and the
// session it was on outlives the detach: a reap costs the viewer, never the work.
func TestDetachTmuxClientDetachesRealClient(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude")
	srv.Attach("claude")
	name := strings.TrimSpace(srv.Run("list-clients", "-F", "#{client_name}"))

	if err := detachTmuxClient(name); err != nil {
		t.Fatalf("detachTmuxClient(%q): %v", name, err)
	}
	deadline := time.Now().Add(detachSettleTimeout)
	var got string
	for {
		got = strings.TrimSpace(srv.Run("list-clients", "-F", "#{client_name}"))
		if got == "" || time.Now().After(deadline) {
			break
		}
		time.Sleep(detachSettlePollStep)
	}
	if got != "" {
		t.Errorf("clients after the detach = %q, want none", got)
	}
	if got := srv.Sessions(); len(got) != 1 || got[0] != "claude" {
		t.Errorf("sessions after the detach = %v, want [claude] untouched", got)
	}
}

// TS-01-14: detaching a client that is not there is an ERROR, so the reaper's failure path is a real
// one rather than a defensive branch.
func TestDetachTmuxClientAbsentClientErrors(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude")

	if err := detachTmuxClient("client-999999"); err == nil {
		t.Error("detachTmuxClient on an absent client = nil, want tmux's can't-find-client exit")
	}
}

// parseTmuxClients parses one client per line as pid/name/session, skipping blank lines and any row
// that does not carry the three fields with a numeric pid. The session name is taken as everything
// past the second space, so a name containing spaces survives intact.
func TestParseTmuxClients(t *testing.T) {
	got := parseTmuxClients("6415 /dev/pts/4 claude\n\n33377 client-33377 my session\nrubbish\n0x10 /dev/pts/9 claude-2\n")
	if len(got) != 2 {
		t.Fatalf("parseTmuxClients = %+v, want the two well-formed rows", got)
	}
	if got[0] != (tmuxClient{pid: 6415, name: "/dev/pts/4", session: "claude"}) {
		t.Errorf("first row = %+v", got[0])
	}
	if got[1] != (tmuxClient{pid: 33377, name: "client-33377", session: "my session"}) {
		t.Errorf("second row = %+v (a session name with a space must survive)", got[1])
	}
	if empty := parseTmuxClients(""); len(empty) != 0 {
		t.Errorf("parseTmuxClients(\"\") = %+v, want none", empty)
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
