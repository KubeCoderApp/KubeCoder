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

// The CLI constructor takes its colour decision from the real os.Stdout — asserted through the
// resolver seam, so the test needs no terminal. The fan-out constructor deliberately does NOT: its
// transcript is a wire payload (surface-③ POST /projects/{verb}) and must never carry escapes.
func TestNewDepsWiresTheColorDecisionAndNewDepsForRepoDoesNot(t *testing.T) {
	orig := stdoutColor
	t.Cleanup(func() { stdoutColor = orig })
	stdoutColor = func() bool { return true }

	if !NewDeps().Color {
		t.Error("NewDeps().Color = false, want the resolved colour decision (true)")
	}
	if NewDepsForRepo("/repo", io.Discard, io.Discard).Color {
		t.Error("NewDepsForRepo().Color = true — the fan-out must never colour, or the remote " +
			"/projects transcript carries escapes into a wire payload")
	}
}

// colorEnabled hands the whole decision to colorprofile: NO_COLOR, CLICOLOR_FORCE, TERM and isatty
// are all honoured, against a non-terminal file so the rules are testable without a terminal.
func TestColorEnabledHonoursTheColorEnvironment(t *testing.T) {
	path := filepath.Join(t.TempDir(), "out.txt")
	if err := os.WriteFile(path, nil, 0o600); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}
	f, err := os.Open(path)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	t.Cleanup(func() { f.Close() })

	cases := []struct {
		name string
		env  []string
		want bool
	}{
		{"no environment at all", nil, false},
		{"a colour TERM but not a terminal (a pipe, a redirect)", []string{"TERM=xterm-256color"}, false},
		{"CLICOLOR_FORCE overrides the absent terminal", []string{"TERM=xterm-256color", "CLICOLOR_FORCE=1"}, true},
		{"NO_COLOR wins over a terminal", []string{"TERM=xterm-256color", "TTY_FORCE=1", "NO_COLOR=1"}, false},
		{"TERM=dumb is not colour-capable", []string{"TERM=dumb", "TTY_FORCE=1"}, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := colorEnabled(f, c.env); got != c.want {
				t.Errorf("colorEnabled(%v) = %v, want %v", c.env, got, c.want)
			}
		})
	}
}

// The CLI constructor's Pwd is the absolute process working directory: it is the one directory the
// manifest is read from (no walk-up, D148), and the not-set-up messages name it.
func TestNewDepsPwdIsTheAbsoluteWorkingDirectory(t *testing.T) {
	t.Chdir(t.TempDir())
	want, err := os.Getwd()
	if err != nil {
		t.Fatalf("Getwd: %v", err)
	}
	got := NewDeps().Pwd
	if got != want || !filepath.IsAbs(got) {
		t.Errorf("NewDeps().Pwd = %q, want the absolute working directory %q", got, want)
	}
}

// Neither production constructor sets Deps.Env: the `kc project` CLI and the remote /projects
// fan-out both hand each statement a nil env, so it inherits the calling process's own. The
// worker's pod-start project walk (internal/setup) is the only caller that pins one.
func TestNeitherConstructorSetsTheStatementEnvironment(t *testing.T) {
	if env := NewDeps().Env; env != nil {
		t.Errorf("NewDeps().Env = %v, want nil (the CLI's statements inherit its own environment)", env)
	}
	if env := NewDepsForRepo("/repo", io.Discard, io.Discard).Env; env != nil {
		t.Errorf("NewDepsForRepo().Env = %v, want nil (the fan-out's statements inherit the daemon's)", env)
	}
}

// NewDeps keeps a run log with the default tail, its file named by the real clock and pid; the
// fan-out constructor keeps neither, so its wire transcript carries no tail and no footer.
func TestNewDepsWiresTheRunLogAndNewDepsForRepoDoesNot(t *testing.T) {
	d := NewDeps()
	if d.LogDir != DefaultLogDir || d.Tail != DefaultTail {
		t.Errorf("NewDeps() LogDir=%q Tail=%d, want %q and %d", d.LogDir, d.Tail, DefaultLogDir, DefaultTail)
	}
	if d.Now == nil || d.Pid != os.Getpid() {
		t.Errorf("NewDeps() must wire the clock and the process id (Now nil=%v, Pid=%d)", d.Now == nil, d.Pid)
	}
	r := NewDepsForRepo("/repo", io.Discard, io.Discard)
	if r.LogDir != "" || r.Tail != 0 {
		t.Errorf("NewDepsForRepo() LogDir=%q Tail=%d, want both zero — the wire transcript stays the status lines", r.LogDir, r.Tail)
	}
}
