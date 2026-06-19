// Package session holds shared helpers for Claude's tmux session + the SessionStart record
// (D041/D061).
//
// The SessionStart hook records the current session id to a JSON file under the per-env
// /work/.kubecoder; both the launch/resume logic and the status reporter read it. It lives
// under /work (not ~/.claude) because the home is shared across all env pods now — two envs
// would otherwise clobber each other's resume id.
package session

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
)

// TmuxSession is the fixed tmux session name Claude runs in.
const TmuxSession = "claude"

// Record is the SessionStart hook's JSON record. Absent/unknown fields decode to zero
// values; reads of a missing or malformed file yield a zero Record.
type Record struct {
	SessionId      string `json:"sessionId"`
	ResumedFrom    string `json:"resumedFrom"`
	Cwd            string `json:"cwd"`
	Source         string `json:"source"`
	LastActivityAt string `json:"lastActivityAt"`
}

// RecordPath returns the per-env session-record path under workRoot.
func RecordPath(workRoot string) string {
	return filepath.Join(workRoot, ".kubecoder", "session.json")
}

// ReadRecord reads the session record, swallowing not-found / parse errors into a zero
// Record (mirrors the Python read_session_record).
func ReadRecord(workRoot string) Record {
	var rec Record
	data, err := os.ReadFile(RecordPath(workRoot))
	if err != nil {
		return Record{}
	}
	if err := json.Unmarshal(data, &rec); err != nil {
		return Record{}
	}
	return rec
}

// TmuxSessionAlive reports whether the named tmux session exists. It is a package var so
// tests can replace it with a scripted fake.
var TmuxSessionAlive = func(name string) bool {
	cmd := exec.Command("tmux", "has-session", "-t", name)
	return cmd.Run() == nil
}
