package session

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// ReadRegistry reads the runtime-state.json registry, swallowing not-found / parse errors
// into an empty registry (forgiving, mirroring the marker read). The worker is the sole
// writer, so a malformed file is treated as "no sessions yet" rather than an error.
func ReadRegistry(workRoot string) contracts.RuntimeState {
	var state contracts.RuntimeState
	data, err := os.ReadFile(RegistryPath(workRoot))
	if err != nil {
		return contracts.RuntimeState{}
	}
	if err := json.Unmarshal(data, &state); err != nil {
		return contracts.RuntimeState{}
	}
	return state
}

// WriteRegistry persists the registry atomically (write temp file + os.Rename), mirroring the
// ZFS status writer, so a reader/monitor never sees a partial file. The worker is the sole
// writer of runtime-state.json.
func WriteRegistry(workRoot string, state contracts.RuntimeState) error {
	path := RegistryPath(workRoot)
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

// LowestFreeName returns the lowest-free name in the claude, claude-2, claude-3, … scheme for
// the given set of in-use names: claude when free, else the first claude-<n> (n ≥ 2) absent.
func LowestFreeName(state contracts.RuntimeState) string {
	used := make(map[string]bool, len(state.Sessions))
	for _, s := range state.Sessions {
		used[s.Name] = true
	}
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

// FoldMarker overwrites the entry's sessionId + lastActivityAt + cwd from the per-session-name
// marker when the marker is present (a non-empty sessionId). The marker carries the SessionStart
// hook's authoritative ABSOLUTE cwd, so folding it lets the row track a mid-session cd and
// self-heal on a registry rebuild (WK-02); the cwd is folded verbatim, never WorkRoot-joined. The
// marker's resumedFrom is not folded — SessionEntry has no resumedFrom field. A missing/zero
// marker is a no-op, leaving the entry's seeded values intact.
func FoldMarker(entry *contracts.SessionEntry, marker Marker) {
	if marker.SessionId == "" {
		return
	}
	entry.SessionId = marker.SessionId
	// Fold the marker's cwd only when non-empty: a marker may legitimately carry an empty cwd,
	// and overwriting a good seeded cwd with "" would lose the recorded launch directory.
	if marker.Cwd != "" {
		entry.Cwd = marker.Cwd
	}
	if ts, ok := parseMarkerTime(marker.LastActivityAt); ok {
		entry.LastActivityAt = ts
	}
}

// parseMarkerTime parses the marker's RFC3339 lastActivityAt; an empty/unparsable value
// reports ok=false so the entry's existing timestamp is kept.
func parseMarkerTime(s string) (t time.Time, ok bool) {
	if s == "" {
		return time.Time{}, false
	}
	parsed, err := time.Parse(time.RFC3339, s)
	if err != nil {
		return time.Time{}, false
	}
	return parsed, true
}
