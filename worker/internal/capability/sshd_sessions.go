package capability

import (
	"log/slog"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// sshdSessionComm is the executable name OpenSSH runs each connection under. Verified against OpenSSH
// 10.0p2: the listener forks one `sshd-session` per connection, whose only child before
// authentication is `sshd-auth`. Only once the user has authenticated does it fork a second
// `sshd-session`, the post-authentication child, which lives as long as the session does — an
// `sftp` transfer and a forward-only `ssh -N` included.
const sshdSessionComm = "sshd-session"

// sshdAcceptedPrefix opens the line sshd logs on every successful authentication ("Accepted
// publickey for ubuntu from 10.1.2.3 port 52144 ssh2: …"). Verified against OpenSSH 10.0p2.
const sshdAcceptedPrefix = "Accepted "

// OpenSessions counts the authenticated SSH and SFTP sessions the supervised daemon holds right now;
// a connection still authenticating is none. With no daemon running there are none, and a session a
// crashed listener left behind is reparented away from it and no longer counted.
func (s *Sshd) OpenSessions() int {
	proc := s.getProc()
	if proc == nil {
		return 0
	}
	table, err := readProcStats(s.procRoot)
	if err != nil {
		slog.Warn("cannot read the process table; counting no SSH session", "path", s.procRoot, "error", err)
		return 0
	}
	return countAuthenticatedSessions(table, proc.Pid())
}

// procStat is one process in a /proc snapshot: its executable name and its parent.
type procStat struct {
	comm string
	ppid int
}

// countAuthenticatedSessions counts the post-authentication children in the listener's tree: an
// `sshd-session` whose parent is an `sshd-session` the listener forked. A shell or command the session
// runs is a level further down, so a fork caught before its exec is not counted.
func countAuthenticatedSessions(table map[int]procStat, listener int) int {
	n := 0
	for _, p := range table {
		if p.comm != sshdSessionComm {
			continue
		}
		if parent, ok := table[p.ppid]; ok && parent.comm == sshdSessionComm && parent.ppid == listener {
			n++
		}
	}
	return n
}

// readProcStats snapshots every process's executable name and parent from /proc/<pid>/stat. A process
// that exits mid-scan drops out; only an unreadable root is an error.
func readProcStats(root string) (map[int]procStat, error) {
	entries, err := os.ReadDir(root)
	if err != nil {
		return nil, err
	}
	table := make(map[int]procStat, len(entries))
	for _, entry := range entries {
		pid, err := strconv.Atoi(entry.Name())
		if err != nil {
			continue
		}
		raw, err := os.ReadFile(filepath.Join(root, entry.Name(), "stat"))
		if err != nil {
			continue
		}
		if st, ok := parseProcStat(string(raw)); ok {
			table[pid] = st
		}
	}
	return table, nil
}

// parseProcStat reads the executable name and the parent pid off a /proc/<pid>/stat line. The name is
// the second field, in parentheses, and may itself hold spaces and parentheses, so it runs from the
// first '(' to the LAST ')'; the state and then the parent pid follow it.
func parseProcStat(line string) (procStat, bool) {
	open := strings.IndexByte(line, '(')
	end := strings.LastIndexByte(line, ')')
	if open < 0 || end < open {
		return procStat{}, false
	}
	fields := strings.Fields(line[end+1:])
	if len(fields) < 2 {
		return procStat{}, false
	}
	ppid, err := strconv.Atoi(fields[1])
	if err != nil {
		return procStat{}, false
	}
	return procStat{comm: line[open+1 : end], ppid: ppid}, true
}
