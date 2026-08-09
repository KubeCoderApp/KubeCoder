package session

import (
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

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

// useProcRoot points the ancestry scan at a fixture process tree for one test, restoring the real
// /proc afterwards. Nothing here reads the host's own /proc.
func useProcRoot(t *testing.T, root string) {
	t.Helper()
	previous := procRoot
	procRoot = root
	t.Cleanup(func() { procRoot = previous })
}

// writeProcEntry writes one process into a fixture /proc, in the two shapes readProcTable parses:
// <pid>/stat as `<pid> (<comm>) <state> <ppid> …` and <pid>/cmdline as NUL-separated argv with a
// trailing NUL. No args writes the empty cmdline of a zombie or a kernel thread.
func writeProcEntry(t *testing.T, root string, pid, ppid int, comm string, args ...string) {
	t.Helper()
	dir := filepath.Join(root, strconv.Itoa(pid))
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	stat := strconv.Itoa(pid) + " (" + comm + ") S " + strconv.Itoa(ppid) + " " + strconv.Itoa(pid) + " 0 -1 4194560 233 0\n"
	if err := os.WriteFile(filepath.Join(dir, "stat"), []byte(stat), 0o644); err != nil {
		t.Fatal(err)
	}
	var cmdline string
	if len(args) > 0 {
		cmdline = strings.Join(args, "\x00") + "\x00"
	}
	if err := os.WriteFile(filepath.Join(dir, "cmdline"), []byte(cmdline), 0o644); err != nil {
		t.Fatal(err)
	}
}

// The reader half of the fence, on a fixture /proc: readProcTable turns the two files into the table
// the classification consumes, so the whole production path admits exactly the ptyHost's client and
// leaves the exec shell's alone. Every failure mode of this reader fails closed, which is
// indistinguishable from "nothing to reap" — so it is asserted rather than inferred.
func TestPtyHostDescendantsOverAFixtureProc(t *testing.T) {
	root := t.TempDir()
	writeProcEntry(t, root, 1, 0, "tini", "/usr/bin/tini", "--")
	writeProcEntry(t, root, 254, 1, "code", "code", "tunnel", "--name", "kubecoder-eac56a")
	writeProcEntry(t, root, 1713, 254, "node (ptyHost)", "node", "/vscode/out/bootstrap-fork", "--type=ptyHost")
	writeProcEntry(t, root, 6415, 1713, "tmux: client", "tmux", "attach", "-t", "=claude-2")
	writeProcEntry(t, root, 7001, 254, "bash", "bash") // an exec shell the tunnel parents
	writeProcEntry(t, root, 7002, 7001, "tmux: client", "tmux", "attach", "-t", "=claude")
	if err := os.MkdirAll(filepath.Join(root, "self"), 0o755); err != nil { // /proc's non-numeric entries
		t.Fatal(err)
	}
	useProcRoot(t, root)

	// 9999 exited between the tmux query and the scan, so it is not in the table and not a descendant.
	got := ptyHostDescendants([]int{6415, 7002, 9999})
	if len(got) != 1 || !got[6415] {
		t.Fatalf("in jurisdiction = %v, want the ptyHost's client {6415} only", got)
	}
}

// A snapshot of a LIVE process table is lossy at both edges and the scan must survive each: a process
// that exits mid-scan loses its files (skipped, never fatal to the round), and a zombie or kernel
// thread has an empty cmdline (kept, or every chain through it breaks).
func TestReadProcTableSurvivesAVanishingProcess(t *testing.T) {
	root := t.TempDir()
	writeProcEntry(t, root, 1, 0, "tini", "/usr/bin/tini")
	writeProcEntry(t, root, 1713, 1, "node", "node", "--type=ptyHost")
	writeProcEntry(t, root, 2000, 1713, "sh") // a zombie between the host and the client: no argv left
	writeProcEntry(t, root, 6415, 2000, "tmux: client", "tmux", "attach")
	writeProcEntry(t, root, 9998, 1, "gone")
	if err := os.Remove(filepath.Join(root, "9998", "cmdline")); err != nil { // exited between the two reads
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(root, "9999"), 0o755); err != nil { // exited before either read
		t.Fatal(err)
	}
	useProcRoot(t, root)

	table, err := readProcTable()
	if err != nil {
		t.Fatalf("readProcTable = %v, want the surviving processes", err)
	}
	for _, pid := range []int{9998, 9999} {
		if _, ok := table[pid]; ok {
			t.Errorf("table holds %d, want the vanished process skipped", pid)
		}
	}
	if e, ok := table[2000]; !ok || e.ppid != 1713 || len(e.args) != 0 {
		t.Errorf("table[2000] = %+v (present %v), want the zombie kept with no argv", e, ok)
	}
	if got := classifyPtyHostDescent(table, []int{6415}); len(got) != 1 || !got[6415] {
		t.Fatalf("in jurisdiction = %v, want {6415} — the chain runs through the zombie", got)
	}
}

// An unreadable /proc puts nothing in jurisdiction, so the reaper detaches nothing: the fence fails
// closed, which is the only safe way for it to fail.
func TestPtyHostDescendantsFailsClosedOnAnUnreadableProc(t *testing.T) {
	useProcRoot(t, filepath.Join(t.TempDir(), "absent"))

	if got := ptyHostDescendants([]int{6415}); len(got) != 0 {
		t.Fatalf("in jurisdiction with no readable /proc = %v, want none", got)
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
