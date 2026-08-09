package session

import (
	"log/slog"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// The phantom-attach reaper's jurisdiction fence lives here: of the tmux clients attached right now,
// which ones are terminals a VS Code window put on the screen? Only those may ever be detached. The
// worker cannot measure liveness for a client it did not parent, and detaching a `kubectl exec` or an
// SSH attach would kick the operator out of a live shell.

// ptyHostArg is the argv flag VS Code's terminal host process carries. The ptyHost is the node
// process that DIRECTLY parents the `tmux attach` clients of every panel its window shows — several
// levels below `code tunnel`, whose descendants also include every exec shell the tunnel spawns, so
// the tunnel is not the fence. It is matched as a whole argv element, not as a substring.
const ptyHostArg = "--type=ptyHost"

// maxAncestryHops bounds one parent-chain walk. The process table is sampled per tick from a LIVE
// /proc, so a pid recycled mid-scan could leave a cycle in the snapshot; a daemon loop must not be
// able to spin on one. The live tree is six deep (tini → worker → code tunnel → sh → node server →
// ptyHost → the client), so the bound is never reached in practice.
const maxAncestryHops = 64

// procRoot is the process filesystem the ancestry scan reads. A package var ONLY so it stays a
// single named constant of the scan; production never reassigns it and no test reads a real /proc —
// the classification is exercised on synthetic tables through the pure functions below.
var procRoot = "/proc"

// procEntry is one process in a /proc snapshot: its parent and its argv.
type procEntry struct {
	ppid int
	args []string
}

// ptyHostDescendants classifies the given tmux client pids against the fence: a client is in
// jurisdiction only if it descends from a ptyHost. No ptyHost running — or a /proc that cannot be
// read — puts nothing in jurisdiction, so the reaper detaches nothing, which is the right way for
// this to fail.
func ptyHostDescendants(pids []int) map[int]bool {
	table, err := readProcTable()
	if err != nil {
		slog.Warn("phantom-attach reaper: cannot read the process table", "path", procRoot, "error", err)
		return nil
	}
	return classifyPtyHostDescent(table, pids)
}

// classifyPtyHostDescent is ptyHostDescendants over an already-read process table — the whole
// decision, pure, so the fence is proved on synthetic trees instead of on whatever the test host
// happens to be running.
func classifyPtyHostDescent(table map[int]procEntry, pids []int) map[int]bool {
	hosts := ptyHostPids(table)
	if len(hosts) == 0 {
		return nil
	}
	out := map[int]bool{}
	for _, pid := range pids {
		if descendsFrom(table, pid, hosts) {
			out[pid] = true
		}
	}
	return out
}

// ptyHostPids returns every ptyHost in the table. There may be more than one — a second VS Code
// server, or one left over from a previous tunnel connection — and descent from ANY of them is
// inside the fence, because every one of them is showing its window's own panels.
func ptyHostPids(table map[int]procEntry) map[int]bool {
	hosts := map[int]bool{}
	for pid, e := range table {
		for _, arg := range e.args {
			if arg == ptyHostArg {
				hosts[pid] = true
				break
			}
		}
	}
	return hosts
}

// descendsFrom reports whether pid has any of roots among its ancestors. A pid missing from the
// table (it exited between the tmux query and the scan) is not a descendant.
func descendsFrom(table map[int]procEntry, pid int, roots map[int]bool) bool {
	for range maxAncestryHops {
		e, ok := table[pid]
		if !ok {
			return false
		}
		if roots[e.ppid] {
			return true
		}
		if e.ppid <= 1 { // reached init (or the kernel's own 0) without meeting a root
			return false
		}
		pid = e.ppid
	}
	return false
}

// readProcTable snapshots every process's parent and argv from /proc. A process that exits mid-scan
// simply drops out — its files vanish between the readdir and the read — which is the only failure a
// snapshot of a live process table has, so a per-pid read error skips that pid rather than failing
// the scan. Only an unreadable /proc itself is an error.
func readProcTable() (map[int]procEntry, error) {
	entries, err := os.ReadDir(procRoot)
	if err != nil {
		return nil, err
	}
	table := make(map[int]procEntry, len(entries))
	for _, entry := range entries {
		pid, err := strconv.Atoi(entry.Name())
		if err != nil {
			continue // /proc's non-numeric entries are not processes
		}
		stat, err := os.ReadFile(filepath.Join(procRoot, entry.Name(), "stat"))
		if err != nil {
			continue
		}
		ppid, ok := parseStatPPid(string(stat))
		if !ok {
			continue
		}
		cmdline, err := os.ReadFile(filepath.Join(procRoot, entry.Name(), "cmdline"))
		if err != nil {
			continue
		}
		table[pid] = procEntry{ppid: ppid, args: parseCmdline(string(cmdline))}
	}
	return table, nil
}

// parseStatPPid extracts the parent pid from a /proc/<pid>/stat line. The scan starts after the LAST
// ')': the second field is the executable name in parentheses and may itself contain spaces and
// parentheses, which is exactly what a whitespace split gets wrong.
func parseStatPPid(line string) (int, bool) {
	end := strings.LastIndex(line, ")")
	if end < 0 {
		return 0, false
	}
	fields := strings.Fields(line[end+1:])
	if len(fields) < 2 { // state, then ppid
		return 0, false
	}
	ppid, err := strconv.Atoi(fields[1])
	if err != nil {
		return 0, false
	}
	return ppid, true
}

// parseCmdline splits a /proc/<pid>/cmdline into its argv elements: NUL-separated, with a trailing
// NUL after the last one. A kernel thread has an empty cmdline and yields no elements.
func parseCmdline(raw string) []string {
	trimmed := strings.TrimRight(raw, "\x00")
	if trimmed == "" {
		return nil
	}
	return strings.Split(trimmed, "\x00")
}
