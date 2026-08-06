package sessioncli

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// TS-03-01 (WK-03): an opened /dev/null classifies non-interactive (false). Before the
// term.IsTerminal fix the os.ModeCharDevice idiom mis-read /dev/null (a char device) as a TTY, so
// `kc session </dev/null` dead-ended; now it takes the no-TTY create-in-cwd arm.
func TestFileIsTerminalDevNull(t *testing.T) {
	f, err := os.Open(os.DevNull)
	if err != nil {
		t.Fatalf("open %s: %v", os.DevNull, err)
	}
	defer f.Close()
	if fileIsTerminal(f) {
		t.Errorf("fileIsTerminal(%s) = true, want false (a char device that is not a terminal)", os.DevNull)
	}
}

// TS-03-02 (WK-03): a regular file (a genuine file redirect) classifies non-interactive (false).
func TestFileIsTerminalRegularFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "redirect")
	f, err := os.Create(path)
	if err != nil {
		t.Fatalf("create temp file: %v", err)
	}
	defer f.Close()
	if fileIsTerminal(f) {
		t.Errorf("fileIsTerminal(regular file) = true, want false")
	}
}

// NewDeps wires AttachedNames to session.AttachedTmuxSessions — the single home for the
// attached-session query (WK-01). The wiring reads that rebindable package var at NewDeps call time,
// so a fake installed before the constructor runs is what the picker sees.
func TestNewDepsWiresAttachedNamesToTheSessionPackage(t *testing.T) {
	previous := session.AttachedTmuxSessions
	t.Cleanup(func() { session.AttachedTmuxSessions = previous })
	session.AttachedTmuxSessions = func() map[string]bool { return map[string]bool{"claude-2": true} }

	got := NewDeps(TransportAuto).AttachedNames()
	if len(got) != 1 || !got["claude-2"] {
		t.Errorf("AttachedNames = %v, want {claude-2} from session.AttachedTmuxSessions", got)
	}
}

// CT-04: NewDeps observes the originating VS Code window from KUBECODER_VSCODE_WINDOW_ID — the
// KUBECODER_ prefix the naming rule requires (D106; the variable is KubeCoder-owned, so no
// upstream-name exemption applies). This is the ONE place the environment is read; every mode takes
// the value off Deps, which is why the routing logic is testable without touching the process
// environment at all.
func TestNewDepsReadsWindowIdEnvVar(t *testing.T) {
	t.Setenv(windowIdEnvVar, "win-a")
	if got := NewDeps(TransportAuto).VSCodeWindowId; got != "win-a" {
		t.Errorf("VSCodeWindowId = %q, want win-a (read from %s)", got, windowIdEnvVar)
	}
	// The `kc session` constructor layers on top of NewDeps, so it inherits the same read.
	if got := NewConnectDeps(TransportAuto, "sub", true, false).VSCodeWindowId; got != "win-a" {
		t.Errorf("NewConnectDeps VSCodeWindowId = %q, want win-a", got)
	}
}

// NewConnectDeps carries BOTH of `kc session`'s own flags onto the Deps the modes read.
func TestNewConnectDepsCarriesTheSessionFlags(t *testing.T) {
	d := NewConnectDeps(TransportAuto, "sub", true, true)
	if d.LaunchCwd != "sub" || !d.LaunchCwdSet || !d.OmitCurrentFolder {
		t.Errorf("NewConnectDeps = %+v, want LaunchCwd sub (set) and OmitCurrentFolder true", d)
	}
}

// An UNSET variable is the normal case, not an error: it yields an empty id, which every subscriber
// accepts (open in every window — the pre-window-id behaviour).
func TestNewDepsWindowIdUnsetIsEmpty(t *testing.T) {
	t.Setenv(windowIdEnvVar, "")
	if got := NewDeps(TransportAuto).VSCodeWindowId; got != "" {
		t.Errorf("VSCodeWindowId = %q, want empty when %s is unset", got, windowIdEnvVar)
	}
}
