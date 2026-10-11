// Package exec is a thin subprocess wrapper for setup steps: it logs the command, captures
// combined output, and returns that output plus a useful error (including stderr) on a
// non-zero exit. The Runner interface is the injectable seam tests fake.
package exec

import (
	"fmt"
	"io"
	"log/slog"
	"os/exec"
	"strings"
)

// Spec describes one command invocation.
type Spec struct {
	// Args is the argv when Shell is false; when Shell is true, Args[0] is the shell command.
	Args []string
	Cwd  string
	Env  []string
	// Shell runs Args[0] via `sh -c` (mirrors subprocess shell=True with a single command).
	Shell bool
	// Output, when set, receives the combined stdout+stderr as the command writes it, instead of
	// it being captured: Run then returns empty output, and its error names the command alone.
	Output io.Writer
}

// Runner runs a command spec, returning the captured combined stdout+stderr (on both success
// and failure) — or streaming it to Spec.Output when that is set — and a non-nil error on a
// non-zero exit.
type Runner interface {
	Run(spec Spec) (string, error)
}

// OSRunner runs commands via os/exec.
type OSRunner struct{}

// Run executes spec, returning the captured combined stdout+stderr, or streaming it to spec.Output
// when that is set. On a non-zero exit it returns the output plus an error including the trimmed
// output; a streamed command's error names the command and its exit status alone.
func (OSRunner) Run(spec Spec) (string, error) {
	var cmd *exec.Cmd
	var printable string
	if spec.Shell {
		printable = spec.Args[0]
		cmd = exec.Command("sh", "-c", spec.Args[0])
	} else {
		printable = strings.Join(spec.Args, " ")
		cmd = exec.Command(spec.Args[0], spec.Args[1:]...)
	}
	cmd.Dir = spec.Cwd
	cmd.Env = spec.Env

	if spec.Cwd != "" {
		slog.Info("run", "cmd", printable, "cwd", spec.Cwd)
	} else {
		slog.Info("run", "cmd", printable)
	}

	if spec.Output != nil {
		cmd.Stdout = spec.Output
		cmd.Stderr = spec.Output
		if err := cmd.Run(); err != nil {
			return "", fmt.Errorf("command failed: %s: %w", printable, err)
		}
		return "", nil
	}

	out, err := cmd.CombinedOutput()
	output := string(out)
	if err != nil {
		detail := strings.TrimSpace(output)
		return output, fmt.Errorf("command failed: %s\n%s", printable, detail)
	}
	return output, nil
}
