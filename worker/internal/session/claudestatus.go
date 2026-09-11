package session

// claudestatus.go is the SINGLE place in the worker that knows Claude Code's per-process status
// file: where it lives, what it holds, and which of its status values mean the session was still
// working. That file is PRIVATE and undocumented — no contract covers it and its shape is pinned to
// whatever `claude` the image ships (it has already drifted between versions) — so nothing outside
// this file may come to depend on it. Everything else consumes only the boolean verdict produced
// here, which is what the registry row's optional `wasWorking` records.

import (
	"encoding/json"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
)

// claudeStatusSubdir is the directory under the shared home holding one <pid>.json status file per
// live `claude` process. The pid in the FILENAME is useless as a key: ~/.claude is the fleet's
// SHARED home (D061), so the directory holds every env pod's files and pids collide across pods.
// The sessionId INSIDE each file is the only sound match.
const claudeStatusSubdir = "sessions"

// workingStatuses is the allowlist of status values that mean the session was still working:
// `busy` (the model mid-turn) and `shell` (the turn had finished but a harness-tracked background
// shell was still running, whose completion notification dies with the pod). Everything else —
// `idle`, `waiting` (a finished turn parked on the OPERATOR, whose question the restart took
// nothing away from), and any value a future `claude` introduces — reads as not working. An
// allowlist rather than a denylist is the whole safety property: an unrecognised value degrades to
// no evidence, never to a false claim.
var workingStatuses = map[string]bool{"busy": true, "shell": true}

// claudeStatusFile is the minimal projection of one status file: the id to match on, the status to
// judge, and the file's own epoch-millisecond stamps that order it against other files for the same
// session. Status is a POINTER because "no status field at all" is a real shape seen live (subagent
// processes write one), distinct from a present-but-empty value. Unknown fields are ignored, so a
// forward-compatible file never breaks the parse.
type claudeStatusFile struct {
	SessionId       string  `json:"sessionId"`
	Status          *string `json:"status"`
	UpdatedAt       int64   `json:"updatedAt"`
	StatusUpdatedAt int64   `json:"statusUpdatedAt"`
}

// recency is the newest instant the file records about itself; a file carrying neither stamp is 0,
// older than any stamped file.
func (f claudeStatusFile) recency() int64 {
	return max(f.UpdatedAt, f.StatusUpdatedAt)
}

// sessionEvidence is the newest file seen so far for one sessionId: its recency and its verdict.
type sessionEvidence struct {
	at      int64
	working bool
}

// claudeActivity is a snapshot of the status directory reduced to what the registry needs:
// sessionId -> was that session still working. A raw status string never escapes this file.
type claudeActivity map[string]bool

// readClaudeActivity takes ONE snapshot of Claude's status directory under home. Callers snapshot
// once and consult it for every row: a status file is named by its process's pid and a new pod's pid
// namespace hands out the previous pod's numbers again, so once the first session has been
// relaunched, re-reading could find a session still queued behind it with its leftover overwritten.
//
// It never fails. Every degradation — no directory, an unreadable file, unparseable JSON, a file
// carrying no sessionId, a file carrying no status — is logged and dropped, leaving that session
// with no entry, which resolves to "was not working". The miss direction is always the harmless one.
func readClaudeActivity(home string) claudeActivity {
	dir := filepath.Join(home, ".claude", claudeStatusSubdir)
	activity := claudeActivity{}

	entries, err := os.ReadDir(dir)
	if err != nil {
		slog.Warn("cannot read Claude's status directory; no session can be shown to have been working",
			"dir", dir, "error", err)
		return activity
	}

	newest := map[string]sessionEvidence{}
	for _, e := range entries {
		if e.IsDir() || !strings.HasSuffix(e.Name(), ".json") {
			continue
		}
		path := filepath.Join(dir, e.Name())
		data, err := os.ReadFile(path)
		if err != nil {
			slog.Warn("unreadable Claude status file; its session cannot be judged", "path", path, "error", err)
			continue
		}
		var f claudeStatusFile
		if err := json.Unmarshal(data, &f); err != nil {
			slog.Warn("unparseable Claude status file; its session cannot be judged", "path", path, "error", err)
			continue
		}
		if f.SessionId == "" {
			slog.Warn("Claude status file carries no sessionId; it cannot be matched to a registry row", "path", path)
			continue
		}
		if f.Status == nil {
			slog.Warn("Claude status file carries no status; its session cannot be judged",
				"path", path, "sessionId", f.SessionId)
			continue
		}
		// A pod killed mid-turn leaves its file behind at its last status, carrying the same sessionId
		// as every later file for that conversation: only the newest file speaks for the session.
		// Files tied on recency cannot be told apart, so any of them claiming work wins — the verdict
		// never depends on the listing order.
		at, working := f.recency(), workingStatuses[*f.Status]
		seen, ok := newest[f.SessionId]
		switch {
		case !ok || at > seen.at:
			newest[f.SessionId] = sessionEvidence{at: at, working: working}
		case at == seen.at:
			newest[f.SessionId] = sessionEvidence{at: at, working: seen.working || working}
		}
	}
	for id, e := range newest {
		activity[id] = e.working
	}

	slog.Info("read Claude's status directory", "dir", dir, "sessions", len(activity))
	return activity
}

// wasWorking reports whether the named session was still working, and LOGS the outcome for every
// row it is asked about so a silent "not working" is always visible. A row with no recorded
// sessionId, and a sessionId with no usable status file (never written, overwritten by a later
// `claude` that drew the same pid, or dropped by readClaudeActivity), both resolve to false.
func (a claudeActivity) wasWorking(name, sessionID string) bool {
	if sessionID == "" {
		slog.Warn("session has no recorded sessionId; recording it as not working", "name", name)
		return false
	}
	working, ok := a[sessionID]
	if !ok {
		slog.Warn("no usable Claude status for session; recording it as not working",
			"name", name, "sessionId", sessionID)
		return false
	}
	slog.Info("recorded session activity evidence", "name", name, "sessionId", sessionID, "wasWorking", working)
	return working
}
