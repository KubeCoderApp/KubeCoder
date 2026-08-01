package sessioncli

import (
	"os"
	"path/filepath"
	"testing"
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

// parseAttachedClients parses one attached session name per line, trimming whitespace and skipping
// blank/trailing lines. This is the pure half of the attachedTmuxSessions live seam (WK-01).
func TestParseAttachedClients(t *testing.T) {
	got := parseAttachedClients("claude\nclaude-2\n")
	if len(got) != 2 || !got["claude"] || !got["claude-2"] {
		t.Errorf("parseAttachedClients = %v, want {claude, claude-2}", got)
	}
}

// A blank line and a trailing empty line (tmux -F output ends with a newline) are skipped — no ""
// name enters the set.
func TestParseAttachedClientsSkipsBlankAndTrailing(t *testing.T) {
	got := parseAttachedClients("claude\n\n  \nclaude-3\n")
	if len(got) != 2 || !got["claude"] || !got["claude-3"] {
		t.Errorf("parseAttachedClients = %v, want {claude, claude-3} (blanks skipped)", got)
	}
	if got[""] {
		t.Errorf("parseAttachedClients kept an empty name: %v", got)
	}
}

// The SAME session name on multiple client rows (two clients attached to one session) dedups into a
// single set member.
func TestParseAttachedClientsDedups(t *testing.T) {
	got := parseAttachedClients("claude\nclaude\nclaude\n")
	if len(got) != 1 || !got["claude"] {
		t.Errorf("parseAttachedClients = %v, want a single deduped {claude}", got)
	}
}

// Empty output (no clients / a degraded query) yields a non-nil EMPTY set — never nil-panic, never
// hide everything. This mirrors attachedTmuxSessions's exec-error degrade (which returns the empty
// set): an empty attached-set hides nothing, so on doubt every session is shown.
func TestParseAttachedClientsEmptyIsNonNilEmpty(t *testing.T) {
	got := parseAttachedClients("")
	if got == nil {
		t.Fatal("parseAttachedClients(\"\") = nil, want a non-nil empty map")
	}
	if len(got) != 0 {
		t.Errorf("parseAttachedClients(\"\") = %v, want an empty set", got)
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
