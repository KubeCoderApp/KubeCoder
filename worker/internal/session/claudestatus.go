package session

// claudestatus.go is the SINGLE place in the worker that knows Claude Code's per-process status
// file: where it lives, what it holds, and which of its status values mean the session was still
// working. That file is PRIVATE and undocumented — no contract covers it and its shape is pinned to
// whatever `claude` the image ships (it has already drifted between versions) — so nothing outside
// this file may come to depend on it. Everything else consumes only the boolean verdicts produced
// here: the registry row's optional `wasWorking` records the working one and `wasWorkingShell` whether
// it was working without a turn in flight, every session list projects the working one live as the
// view's `working`, and the environment's use reads the mid-turn one.

import (
	"context"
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

// midTurnStatus is the one status value that means a turn is in flight. `shell` is working but not
// mid-turn: its turn has ended, and counting the background shell it left running would hold the
// environment in use for as long as that shell runs.
const midTurnStatus = "busy"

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

// sessionEvidence is the newest file seen so far for one sessionId: its recency and its verdicts.
type sessionEvidence struct {
	at      int64
	verdict claudeVerdict
}

// claudeVerdict is what one session's newest status file says: whether the session was still working
// (busy or shell), and whether it was mid-turn (busy alone).
type claudeVerdict struct {
	working bool
	midTurn bool
}

// claudeActivity is a snapshot of the status directory reduced to the verdicts the worker needs, per
// sessionId. A raw status string never escapes this file.
type claudeActivity map[string]claudeVerdict

// claudeStatusDir is Claude's status directory under home.
func claudeStatusDir(home string) string {
	return filepath.Join(home, ".claude", claudeStatusSubdir)
}

// readClaudeActivity takes ONE snapshot of Claude's status directory under home for the restore path.
// Callers snapshot once and consult it for every row: a status file is named by its process's pid and
// a new pod's pid namespace hands out the previous pod's numbers again, so once the first session has
// been relaunched, re-reading could find a session still queued behind it with its leftover
// overwritten.
//
// It never fails. Every degradation — no directory, an unreadable file, unparseable JSON, a file
// carrying no sessionId, a file carrying no status — is logged at Warn and dropped, leaving that
// session with no entry, which resolves to "was not working". The miss direction is always the
// harmless one.
func readClaudeActivity(home string) claudeActivity {
	activity := scanClaudeActivity(home, slog.LevelWarn)
	slog.Info("read Claude's status directory", "dir", claudeStatusDir(home), "sessions", len(activity))
	return activity
}

// listClaudeActivity is readClaudeActivity for the session-list path, which every surface-③ list,
// `/status` pull and localhost list takes once: the same snapshot and verdicts, with no summary line
// and every degradation logged at Debug. A status-less file is a shape live `claude` processes write,
// and the directory is the fleet's shared one, so a Warn per degraded file would repeat on every list
// served.
func listClaudeActivity(home string) claudeActivity {
	return scanClaudeActivity(home, slog.LevelDebug)
}

// scanClaudeActivity reads the status directory once, logging each degradation at degraded.
func scanClaudeActivity(home string, degraded slog.Level) claudeActivity {
	dir := claudeStatusDir(home)
	activity := claudeActivity{}
	logDegraded := func(msg string, args ...any) {
		slog.Log(context.Background(), degraded, msg, args...)
	}

	entries, err := os.ReadDir(dir)
	if err != nil {
		logDegraded("cannot read Claude's status directory; no session can be shown to have been working",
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
			logDegraded("unreadable Claude status file; its session cannot be judged", "path", path, "error", err)
			continue
		}
		var f claudeStatusFile
		if err := json.Unmarshal(data, &f); err != nil {
			logDegraded("unparseable Claude status file; its session cannot be judged", "path", path, "error", err)
			continue
		}
		if f.SessionId == "" {
			logDegraded("Claude status file carries no sessionId; it cannot be matched to a registry row", "path", path)
			continue
		}
		if f.Status == nil {
			logDegraded("Claude status file carries no status; its session cannot be judged",
				"path", path, "sessionId", f.SessionId)
			continue
		}
		// A pod killed mid-turn leaves its file behind at its last status, carrying the same sessionId
		// as every later file for that conversation: only the newest file speaks for the session.
		// Files tied on recency cannot be told apart, so any of them claiming work (or a turn) wins —
		// the verdicts never depend on the listing order.
		at := f.recency()
		verdict := claudeVerdict{working: workingStatuses[*f.Status], midTurn: *f.Status == midTurnStatus}
		seen, ok := newest[f.SessionId]
		switch {
		case !ok || at > seen.at:
			newest[f.SessionId] = sessionEvidence{at: at, verdict: verdict}
		case at == seen.at:
			newest[f.SessionId] = sessionEvidence{at: at, verdict: claudeVerdict{
				working: seen.verdict.working || verdict.working,
				midTurn: seen.verdict.midTurn || verdict.midTurn,
			}}
		}
	}
	for id, e := range newest {
		activity[id] = e.verdict
	}
	return activity
}

// evidence returns the named session's verdicts for a capture point, and LOGS the outcome for every
// row it is asked about so a silent "not working" is always visible. A row with no recorded
// sessionId, and a sessionId with no usable status file (never written, overwritten by a later
// `claude` that drew the same pid, or dropped by readClaudeActivity), both resolve to not working.
func (a claudeActivity) evidence(name, sessionID string) claudeVerdict {
	if sessionID == "" {
		slog.Warn("session has no recorded sessionId; recording it as not working", "name", name)
		return claudeVerdict{}
	}
	verdict, ok := a[sessionID]
	if !ok {
		slog.Warn("no usable Claude status for session; recording it as not working",
			"name", name, "sessionId", sessionID)
		return claudeVerdict{}
	}
	slog.Info("recorded session activity evidence", "name", name, "sessionId", sessionID,
		"wasWorking", verdict.working, "midTurn", verdict.midTurn)
	return verdict
}

// isWorking is the list path's per-row verdict: evidence's working one, without its per-row log. A
// row with no recorded sessionId, or whose sessionId has no usable status file, is not working.
func (a claudeActivity) isWorking(sessionID string) bool {
	return a[sessionID].working
}

// isMidTurn reports whether the session has a turn in flight. A turn parked on the operator
// (`waiting`), a finished one (`idle`, `shell`), no usable file and no recorded sessionId all read as
// not mid-turn.
func (a claudeActivity) isMidTurn(sessionID string) bool {
	return a[sessionID].midTurn
}
