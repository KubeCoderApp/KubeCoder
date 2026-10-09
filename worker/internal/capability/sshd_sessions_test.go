package capability

import (
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"testing"
)

// listenerPid is the supervised listener in the fixture trees below.
const listenerPid = 740

// liveTree is the process tree sampled live from OpenSSH 10.0p2 under the worker's own config, as
// pid -> (comm, ppid): one authenticated shell session running a command, one forward-only `ssh -N`,
// one connection mid-authentication, one TCP connection that never spoke SSH, and a second sshd the
// worker does not supervise holding an authenticated session of its own.
func liveTree() map[int]procStat {
	return map[int]procStat{
		1:      {comm: "pause", ppid: 0},
		101:    {comm: "tini", ppid: 0},
		107:    {comm: "worker", ppid: 101},
		740:    {comm: "sshd", ppid: 107},
		121947: {comm: "sshd-session", ppid: 740}, // ubuntu [priv]
		121956: {comm: "sshd-session", ppid: 121947},
		121960: {comm: "sleep", ppid: 121956},
		121948: {comm: "sshd-session", ppid: 740}, // ubuntu [priv], `ssh -N`
		121958: {comm: "sshd-session", ppid: 121948},
		122021: {comm: "sshd-session", ppid: 740}, // [accepted], authenticating
		122022: {comm: "sshd-auth", ppid: 122021},
		122023: {comm: "sshd-session", ppid: 740}, // [accepted], no SSH spoken
		121924: {comm: "sshd", ppid: 101},
		130001: {comm: "sshd-session", ppid: 121924},
		130002: {comm: "sshd-session", ppid: 130001},
	}
}

// An authenticated session is a post-authentication `sshd-session` child of a connection the
// supervised listener forked: the shell session and the forward-only one count, the connection
// mid-authentication and the silent one do not, and neither does another daemon's session.
func TestCountAuthenticatedSessionsOnTheLiveTree(t *testing.T) {
	if got := countAuthenticatedSessions(liveTree(), listenerPid); got != 2 {
		t.Errorf("authenticated sessions = %d, want 2", got)
	}
}

// A session's own command, caught between its fork and its exec, still carries the session's name;
// it is a level below the post-authentication child and is not a second session.
func TestCountAuthenticatedSessionsIgnoresAForkBeforeItsExec(t *testing.T) {
	tree := map[int]procStat{
		740: {comm: "sshd", ppid: 107},
		800: {comm: "sshd-session", ppid: 740},
		801: {comm: "sshd-session", ppid: 800},
		802: {comm: "sshd-session", ppid: 801},
	}
	if got := countAuthenticatedSessions(tree, listenerPid); got != 1 {
		t.Errorf("authenticated sessions = %d, want 1", got)
	}
}

// The executable name runs from the first '(' to the last ')', so a name holding either still parses
// and the parent pid is the field after the state.
func TestParseProcStat(t *testing.T) {
	for _, tc := range []struct {
		line string
		want procStat
		ok   bool
	}{
		{line: "121956 (sshd-session) S 121947 121947 121947 0 -1", want: procStat{comm: "sshd-session", ppid: 121947}, ok: true},
		{line: "42 (a (b) c) R 7 42 42 0 -1", want: procStat{comm: "a (b) c", ppid: 7}, ok: true},
		{line: "42 (x) S", ok: false},
		{line: "42 x S 7", ok: false},
		{line: "42 (x) S notapid", ok: false},
	} {
		got, ok := parseProcStat(tc.line)
		if ok != tc.ok || got != tc.want {
			t.Errorf("parseProcStat(%q) = %+v, %v; want %+v, %v", tc.line, got, ok, tc.want, tc.ok)
		}
	}
}

// writeProcTree lays a tree out as a /proc fixture: one <pid>/stat per process, plus the entries a
// real /proc holds that are not processes.
func writeProcTree(t *testing.T, tree map[int]procStat) string {
	t.Helper()
	root := t.TempDir()
	for pid, p := range tree {
		dir := filepath.Join(root, fmt.Sprint(pid))
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		stat := fmt.Sprintf("%d (%s) S %d %d %d 0 -1\n", pid, p.comm, p.ppid, pid, pid)
		if err := os.WriteFile(filepath.Join(dir, "stat"), []byte(stat), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.MkdirAll(filepath.Join(root, "self"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "uptime"), []byte("1 1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	return root
}

// OpenSessions reads the process table and counts under the running daemon's own pid.
func TestOpenSessionsCountsUnderTheRunningListener(t *testing.T) {
	s := newTestSshd(t, nil)
	s.procRoot = writeProcTree(t, liveTree())
	if got := s.OpenSessions(); got != 0 {
		t.Fatalf("OpenSessions with no daemon = %d, want 0", got)
	}

	proc := newFakeSshdProc()
	proc.pid = listenerPid
	s.setProc(proc)
	if got := s.OpenSessions(); got != 2 {
		t.Errorf("OpenSessions = %d, want 2", got)
	}

	s.procRoot = filepath.Join(t.TempDir(), "no-proc")
	if got := s.OpenSessions(); got != 0 {
		t.Errorf("OpenSessions over an unreadable process table = %d, want 0", got)
	}
}

// Every authentication sshd logs fires the login signal, a session process's line included; a
// failed or abandoned authentication and every other line do not.
func TestSshdLoginSignalFiresOnEachAuthentication(t *testing.T) {
	s := newTestSshd(t, nil)
	var mu sync.Mutex
	logins := 0
	s.loginSignal = func() { mu.Lock(); logins++; mu.Unlock() }
	count := func() int { mu.Lock(); defer mu.Unlock(); return logins }
	key, _ := makeHostKey(t)
	if err := os.WriteFile(s.path(sshdHostKeyFile), []byte(key), 0o600); err != nil {
		t.Fatalf("seed host key: %v", err)
	}
	procs, release := scriptedProcs(s)
	supervise(t, s, release)

	proc := <-procs
	proc.say("Server listening on 0.0.0.0 port 44522.")
	proc.say("Connection closed by authenticating user ubuntu 127.0.0.1 port 35640 [preauth]")
	proc.say("Accepted publickey for ubuntu from 127.0.0.1 port 35626 ssh2: ED25519 SHA256:qoM5VzGn88zDNYG13DghhRGwxIrgAHJHi9LjReM8QDE")
	proc.say("Received disconnect from 127.0.0.1 port 35626:11: disconnected by user")
	proc.say("Disconnected from user ubuntu 127.0.0.1 port 35626")
	proc.say("Accepted publickey for ubuntu from 127.0.0.1 port 35632 ssh2: ED25519 SHA256:qoM5VzGn88zDNYG13DghhRGwxIrgAHJHi9LjReM8QDE")
	// A pipe write returns only once the reader has asked for more, which it does only after acting on
	// every line already read: once this one is taken, every line above has been handled.
	proc.say("Server listening on :: port 44522.")

	if got := count(); got != 2 {
		t.Errorf("login signals = %d, want 2 (one per Accepted line)", got)
	}
}
