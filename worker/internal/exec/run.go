// Package exec is a thin subprocess wrapper for setup steps: it logs the command, captures
// output, and returns a useful error (including stderr) on a non-zero exit so the message
// lands on /readyz. The Runner interface is the injectable seam tests fake.
package exec

import (
	"fmt"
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
}

// Runner runs a command spec.
type Runner interface {
	Run(spec Spec) error
}

// OSRunner runs commands via os/exec.
type OSRunner struct{}

// Run executes spec, returning an error including captured stderr/stdout on a non-zero exit.
func (OSRunner) Run(spec Spec) error {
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

	out, err := cmd.CombinedOutput()
	if err != nil {
		detail := strings.TrimSpace(string(out))
		return fmt.Errorf("command failed: %s\n%s", printable, detail)
	}
	return nil
}
