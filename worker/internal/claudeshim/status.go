package claudeshim

import (
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"time"
)

// claudeStatusSubdir is the directory under the home holding one <pid>.json status file per live
// `claude` process. The worker reads every file in it and matches sessions on the `sessionId`
// INSIDE each one, because the shared home collects several pods' files and pids collide across
// them (worker/internal/session/claudestatus.go).
const claudeStatusSubdir = "sessions"

// statusPath is this process's own status file. The pid in the name is the shim's own, as the real
// binary's is its own.
func (s *shim) statusPath() string {
	return filepath.Join(s.home, ".claude", claudeStatusSubdir, strconv.Itoa(s.opts.Pid)+".json")
}

// writeStatus writes the status file an interactive session holds open, from the capture of one:
// this run's session id, pid, cwd and clock, and the captured `idle`. It is never rewritten to
// `busy` — the shim answers a turn in the time it takes to append two records, so there is no
// window in which a worker read would find one, and `idle` is a status the reader's allowlist reads
// as not working.
func (s *shim) writeStatus() error {
	records, err := goldenRecords(GoldenStatusInteractive)
	if err != nil {
		return err
	}
	status := newReplacer(records, s.sessionID, s.opts.Cwd, s.home).rewrite(records[0]).(map[string]any)
	now := time.Now().UnixMilli()
	status["sessionId"] = s.sessionID
	status["pid"] = s.opts.Pid
	status["cwd"] = s.opts.Cwd
	status["startedAt"] = now
	status["updatedAt"] = now
	status["statusUpdatedAt"] = now

	body, err := marshalRecord(status)
	if err != nil {
		return err
	}
	path := s.statusPath()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	return os.WriteFile(path, append(body, '\n'), 0o644)
}

// removeStatus deletes the status file the run holds, as the real binary does when it exits: a file
// left behind would claim a session the pod no longer runs.
func (s *shim) removeStatus() {
	if err := os.Remove(s.statusPath()); err != nil {
		fmt.Fprintf(s.opts.Stderr, "claude: %v\n", err)
	}
}
