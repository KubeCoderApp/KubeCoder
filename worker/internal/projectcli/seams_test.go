package projectcli

import (
	"io"
	"os"
	"path/filepath"
	"testing"
)

// The CLI constructor takes its width from the real terminal — asserted through the resolver seam, so
// the test needs no TTY. The fan-out constructor deliberately does NOT: its transcript is a wire
// payload (surface-③ POST /projects/{verb}), so it must always render the no-TTY fallback layout.
func TestNewDepsWiresTheTerminalWidthAndNewDepsForRepoDoesNot(t *testing.T) {
	orig := stdoutWidth
	t.Cleanup(func() { stdoutWidth = orig })
	stdoutWidth = func() int { return 120 }

	if got := NewDeps().Width; got != 120 {
		t.Errorf("NewDeps().Width = %d, want 120 (the resolved terminal width)", got)
	}
	if got := NewDepsForRepo("/repo", io.Discard, io.Discard).Width; got != 0 {
		t.Errorf("NewDepsForRepo().Width = %d, want 0 — the fan-out must never carry a width, or the "+
			"remote /projects transcript becomes terminal-width-dependent", got)
	}
}

// A non-terminal sink (a regular file, /dev/null) has no usable width ⇒ 0, the fallback signal.
func TestTerminalWidthOfANonTerminalIsZero(t *testing.T) {
	regular := filepath.Join(t.TempDir(), "out.txt")
	if err := os.WriteFile(regular, nil, 0o600); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}
	for _, path := range []string{regular, os.DevNull} {
		f, err := os.Open(path)
		if err != nil {
			t.Fatalf("Open(%s): %v", path, err)
		}
		if got := terminalWidth(f); got != 0 {
			t.Errorf("terminalWidth(%s) = %d, want 0 (not a terminal)", path, got)
		}
		f.Close()
	}
}
