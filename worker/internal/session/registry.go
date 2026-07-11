package session

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// ReadRegistry reads the runtime-state.json registry from the private state dir, swallowing
// not-found / parse errors into an empty registry (forgiving). The worker is the sole writer,
// so a malformed file is treated as "no sessions yet" rather than an error.
func ReadRegistry() contracts.RuntimeState {
	var state contracts.RuntimeState
	data, err := os.ReadFile(RegistryPath())
	if err != nil {
		return contracts.RuntimeState{}
	}
	if err := json.Unmarshal(data, &state); err != nil {
		return contracts.RuntimeState{}
	}
	return state
}

// WriteRegistry persists the registry atomically (write temp file + os.Rename) to the private
// state dir, so a reader/monitor never sees a partial file. The worker is the sole writer of
// runtime-state.json.
func WriteRegistry(state contracts.RuntimeState) error {
	path := RegistryPath()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	data, err := json.MarshalIndent(state, "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// LowestFreeName returns the lowest-free name in the claude, claude-2, claude-3, … scheme for the
// durable tmux registry alone. It is the tmux-only convenience over LowestFreeNameOver (the
// cross-kind authority widens the used-set to the union of tmux rows and live headless names, D-075).
func LowestFreeName(state contracts.RuntimeState) string {
	used := make(map[string]bool, len(state.Sessions))
	for _, s := range state.Sessions {
		used[s.Name] = true
	}
	return LowestFreeNameOver(used)
}

// LowestFreeNameOver returns the lowest-free name in the claude, claude-2, claude-3, … scheme for an
// arbitrary in-use set: claude when free, else the first claude-<n> (n ≥ 2) absent. It is the single
// naming-scheme source of truth shared by the tmux registry (LowestFreeName) and the cross-kind
// NameAuthority, which allocates over the UNION of the durable tmux rows and the live headless set
// (slice 075) so a headless create and a tmux start can never be handed the same name.
func LowestFreeNameOver(used map[string]bool) string {
	if !used[TmuxSession] {
		return TmuxSession
	}
	for n := 2; ; n++ {
		name := fmt.Sprintf("%s-%d", TmuxSession, n)
		if !used[name] {
			return name
		}
	}
}

// FoldReport overwrites the entry's sessionId + cwd + lastActivityAt from a started-session
// report when the report is present (a non-empty sessionId). The report carries the SessionStart
// hook's authoritative ABSOLUTE cwd, so folding it lets the row track a mid-session cd and
// self-heal on a registry rebuild; the cwd is folded verbatim, never WorkRoot-joined. The report's
// resumedFrom is not folded — SessionEntry has no resumedFrom field (it is held in the report
// holder for the status derivation). An empty/zero report is a no-op, leaving the entry's seeded
// values intact.
func FoldReport(entry *contracts.SessionEntry, report Report) {
	if report.SessionId == "" {
		return
	}
	entry.SessionId = report.SessionId
	// Fold the report's cwd only when non-empty: a report may legitimately carry an empty cwd,
	// and overwriting a good seeded cwd with "" would lose the recorded launch directory.
	if report.Cwd != "" {
		entry.Cwd = report.Cwd
	}
	if ts, ok := parseReportTime(report.LastActivityAt); ok {
		entry.LastActivityAt = ts
	}
}

// parseReportTime parses the report's RFC3339 lastActivityAt; an empty/unparsable value reports
// ok=false so the entry's existing timestamp is kept.
func parseReportTime(s string) (t time.Time, ok bool) {
	if s == "" {
		return time.Time{}, false
	}
	parsed, err := time.Parse(time.RFC3339, s)
	if err != nil {
		return time.Time{}, false
	}
	return parsed, true
}
