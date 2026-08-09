package session

import "testing"

// liveTree is the process tree the design of record captured on a live env pod, plus the two client
// shapes the fence must exclude: a shell the tunnel itself parents (a runtime exec) and an SSH
// attach. No test here reads a real /proc — the fence is proved on this table through the pure
// classification.
func liveTree() map[int]procEntry {
	return map[int]procEntry{
		1:    {ppid: 0, args: []string{"/usr/bin/tini", "--"}},
		58:   {ppid: 1, args: []string{"/opt/kubecoder/bin/worker"}},
		254:  {ppid: 58, args: []string{"code", "tunnel", "--name", "kubecoder-eac56a"}},
		1649: {ppid: 254, args: []string{"sh", "-c", "/vscode/code-server --start-server"}},
		1653: {ppid: 1649, args: []string{"node", "/vscode/out/server-main.js"}},
		1713: {ppid: 1653, args: []string{"node", "/vscode/out/bootstrap-fork", "--type=ptyHost"}},
		6415: {ppid: 1713, args: []string{"tmux", "attach", "-t", "=claude-2"}},
		6528: {ppid: 1713, args: []string{"tmux", "attach", "-t", "=claude-3"}},
		7001: {ppid: 254, args: []string{"bash"}}, // an exec shell the tunnel parents
		7002: {ppid: 7001, args: []string{"tmux", "attach", "-t", "=claude"}},
		8001: {ppid: 1, args: []string{"sshd: root@pts/9"}},
		8002: {ppid: 8001, args: []string{"tmux", "attach", "-t", "=claude"}},
	}
}

// The fence admits exactly the clients the ptyHost parents. The counterfactual is asserted on the
// same tree: the tunnel-descent test that was considered instead IS several levels wider — it admits
// the exec shell's client — which is why descent is measured from the ptyHost.
func TestPtyHostFenceAdmitsOnlyPtyHostDescendants(t *testing.T) {
	table := liveTree()
	got := classifyPtyHostDescent(table, []int{6415, 6528, 7002, 8002})

	if len(got) != 2 || !got[6415] || !got[6528] {
		t.Fatalf("in jurisdiction = %v, want the two ptyHost clients {6415, 6528}", got)
	}
	if !descendsFrom(table, 7002, map[int]bool{254: true}) {
		t.Errorf("the exec shell's client does not descend from `code tunnel`, so the fence's width is unobservable here")
	}
}

// No ptyHost running — no VS Code window has ever opened a terminal in this pod — puts nothing in
// jurisdiction, so the reaper detaches nothing.
func TestPtyHostFenceWithNoPtyHost(t *testing.T) {
	table := liveTree()
	delete(table, 1713)
	table[6415] = procEntry{ppid: 1653, args: []string{"tmux", "attach", "-t", "=claude-2"}}

	if got := classifyPtyHostDescent(table, []int{6415, 7002, 8002}); len(got) != 0 {
		t.Fatalf("in jurisdiction with no ptyHost = %v, want none", got)
	}
}

// Two VS Code servers can be up at once — a second window, or a ptyHost left from a previous tunnel
// connection — and each shows its own panels, so descent from ANY of them is inside the fence.
func TestPtyHostFenceAcrossTwoPtyHosts(t *testing.T) {
	table := liveTree()
	table[2713] = procEntry{ppid: 1653, args: []string{"node", "/vscode/out/bootstrap-fork", "--type=ptyHost"}}
	table[9001] = procEntry{ppid: 2713, args: []string{"tmux", "attach", "-t", "=claude"}}

	got := classifyPtyHostDescent(table, []int{6415, 9001, 8002})
	if len(got) != 2 || !got[6415] || !got[9001] {
		t.Fatalf("in jurisdiction = %v, want a client under each ptyHost {6415, 9001}", got)
	}
}

// The ptyHost is matched on a whole argv element: a process whose argv merely contains the flag as a
// prefix of something else is not a terminal host.
func TestPtyHostPidsMatchesWholeArgvElement(t *testing.T) {
	table := map[int]procEntry{
		10: {ppid: 1, args: []string{"node", "--type=ptyHost"}},
		11: {ppid: 1, args: []string{"node", "--type=ptyHostess"}},
		12: {ppid: 1, args: []string{"grep", "--type=ptyHost extension"}},
	}
	got := ptyHostPids(table)
	if len(got) != 1 || !got[10] {
		t.Fatalf("ptyHostPids = %v, want {10} only", got)
	}
}

// The table is a snapshot of a LIVE process table, so a pid recycled mid-scan can leave a cycle in
// it. The walk is bounded, so a daemon loop can never spin on one.
func TestDescendsFromIsBoundedOnACycle(t *testing.T) {
	table := map[int]procEntry{
		10: {ppid: 11},
		11: {ppid: 10},
	}
	if descendsFrom(table, 10, map[int]bool{99: true}) {
		t.Fatal("descendsFrom on a cyclic table = true, want false")
	}
}

// parseStatPPid reads the parent pid past the LAST ')' — the executable name field may itself carry
// spaces and parentheses, which is what a whitespace split gets wrong.
func TestParseStatPPid(t *testing.T) {
	cases := []struct {
		name string
		line string
		want int
		ok   bool
	}{
		{"plain", "6415 (tmux: client) S 1713 6415 1713 34816 6415 4194304 233 0 0 0", 1713, true},
		{"comm with spaces and parens", "1713 (node (ptyHost)) S 1653 1653 1653 0 -1 4194560 90 0", 1653, true},
		{"init", "1 (tini) S 0 1 1 0 -1 4194560 254 0", 0, true},
		{"no comm close", "6415 tmux client S 1713", 0, false},
		{"truncated", "6415 (tmux) S", 0, false},
		{"non-numeric ppid", "6415 (tmux) S parent 6415", 0, false},
	}
	for _, c := range cases {
		got, ok := parseStatPPid(c.line)
		if ok != c.ok || got != c.want {
			t.Errorf("parseStatPPid(%s) = (%d, %v), want (%d, %v)", c.name, got, ok, c.want, c.ok)
		}
	}
}

// parseCmdline splits the NUL-separated argv, trailing NUL included; a kernel thread's empty cmdline
// yields no elements rather than one empty one.
func TestParseCmdline(t *testing.T) {
	got := parseCmdline("node\x00/vscode/out/bootstrap-fork\x00--type=ptyHost\x00")
	if len(got) != 3 || got[0] != "node" || got[2] != "--type=ptyHost" {
		t.Fatalf("parseCmdline = %q, want the three argv elements", got)
	}
	if empty := parseCmdline(""); len(empty) != 0 {
		t.Errorf("parseCmdline(\"\") = %q, want no elements", empty)
	}
	if kernel := parseCmdline("\x00"); len(kernel) != 0 {
		t.Errorf("parseCmdline of a kernel thread = %q, want no elements", kernel)
	}
}
