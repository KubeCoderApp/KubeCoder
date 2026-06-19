// Package session holds the shared helpers for Claude's tmux sessions: the multi-session
// runtime-state registry, the per-session-name marker the SessionStart hook writes, and the
// tmux-liveness seam (D041/D061).
//
// The worker is the SOLE writer of the registry file (runtime-state.json). The SessionStart
// hook writes a per-session-name marker keyed by $KUBECODER_SESSION_NAME; the worker folds
// the marker's authoritative sessionId + lastActivityAt into the registry under its own
// atomic write. Both files live under the per-env /work/.kubecoder (not ~/.claude) because
// the home is shared across all env pods — two envs would otherwise clobber each other's
// resume ids.
package session

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
)

// TmuxSession is the tmux session name of the boot Claude session; it is also the first
// (lowest-free) registry name and the representative session for WK-09 reporting.
const TmuxSession = "claude"

// Marker is the per-session-name marker the SessionStart hook writes. It carries the same
// fields the old flat record carried (sessionId, resumedFrom, cwd, source, lastActivityAt);
// it is a worker-owned, non-wire shape. Absent/unknown fields decode to zero values; reads of
// a missing or malformed file yield a zero Marker.
//
// resumedFrom is set only when Claude actually resumed (source == "resume"). The worker folds
// only sessionId + lastActivityAt into the registry (SessionEntry has no resumedFrom); the
// resumedFrom value is read straight from the marker by the WK-09 status derivation.
type Marker struct {
	SessionId      string `json:"sessionId"`
	ResumedFrom    string `json:"resumedFrom"`
	Cwd            string `json:"cwd"`
	Source         string `json:"source"`
	LastActivityAt string `json:"lastActivityAt"`
}

// RegistryPath returns the per-env runtime-state.json registry path under workRoot.
func RegistryPath(workRoot string) string {
	return filepath.Join(workRoot, ".kubecoder", "runtime-state.json")
}

// MarkerDir returns the directory the per-session-name markers live in under workRoot. The
// SessionStart hook keys each marker file by $KUBECODER_SESSION_NAME inside this directory.
func MarkerDir(workRoot string) string {
	return filepath.Join(workRoot, ".kubecoder", "sessions")
}

// MarkerPath returns the per-session-name marker path under workRoot, keyed by the tmux
// session name (the value the worker injects as $KUBECODER_SESSION_NAME at launch).
func MarkerPath(workRoot, name string) string {
	return filepath.Join(MarkerDir(workRoot), name+".json")
}

// EnvVarSessionName is the env var the worker injects into the tmux session environment at
// launch so the SessionStart hook can key its marker by the worker-chosen session name.
const EnvVarSessionName = "KUBECODER_SESSION_NAME"

// ReadMarker reads the per-session-name marker, swallowing not-found / parse errors into a
// zero Marker (forgiving, mirroring the hook's last-writer-wins overwrite).
func ReadMarker(workRoot, name string) Marker {
	var m Marker
	data, err := os.ReadFile(MarkerPath(workRoot, name))
	if err != nil {
		return Marker{}
	}
	if err := json.Unmarshal(data, &m); err != nil {
		return Marker{}
	}
	return m
}

// RemoveMarker deletes the per-session-name marker, ignoring a not-exist error. Per-name
// markers are keyed by name and reused across sessions, so the worker removes a name's marker
// before relaunching it fresh (and when removing its entry) so a stale prior-session id can
// never be folded into the fresh launch.
func RemoveMarker(workRoot, name string) error {
	if err := os.Remove(MarkerPath(workRoot, name)); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	return nil
}

// TmuxTarget builds the EXACT-match tmux target token for a session name. tmux's `-t <name>`
// PREFIX-matches when the exact name is absent (so `-t claude` would resolve to `claude-2`); a
// target beginning with `=` disables that prefix/pattern matching and selects only the session
// named exactly <name>. Every `-t` targeting site (has-session, kill-session, attach) must use
// this so an op on a name never crosses a name that extends it (#39). Exported so the sessioncli
// attach site shares this single source of truth for the exact-match form.
func TmuxTarget(name string) string {
	return "=" + name
}

// runTmux runs a tmux subcommand. It is a package var (mirroring the TmuxSessionAlive seam
// style) so tests can replace it with a recorder and assert the exact argv reaches tmux
// without launching a real binary.
var runTmux = func(args ...string) error {
	return exec.Command("tmux", args...).Run()
}

// TmuxSessionAlive reports whether the named tmux session exists. It targets the session by its
// EXACT name (TmuxTarget) so a liveness check for `claude` never matches `claude-2`. It is a
// package var so tests can replace it with a scripted fake (and the boot-status reporter,
// launcher skip-if-alive, manager monitor/restore/list all share this one seam).
var TmuxSessionAlive = func(name string) bool {
	cmd := exec.Command("tmux", "has-session", "-t", TmuxTarget(name))
	return cmd.Run() == nil
}

// killTmuxSession kills the named tmux session via the runTmux seam, targeting it by its EXACT
// name (TmuxTarget) so a kill of `claude` never crosses `claude-2`. Killing an absent session
// is a no-op (the stop primitive is idempotent), so the liveness guard short-circuits and a
// "session not found" exit is never reached.
func killTmuxSession(name string) error {
	if !TmuxSessionAlive(name) {
		return nil
	}
	return runTmux("kill-session", "-t", TmuxTarget(name))
}
