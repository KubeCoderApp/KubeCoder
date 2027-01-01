// Command claude-shim is the `claude` stand-in the worker's own test suite runs in place of the real
// binary, and the binary the shim image ships at /bin/claude for the k3s CI gate's environments. It
// is argv[0]-agnostic — installed under the name `claude`, it is what the worker's launcher and its
// headless engine spawn — and it is nothing but the process's world handed to internal/claudeshim,
// which holds both modes and reads nothing of the process itself.
package main

import (
	"fmt"
	"os"
	"os/signal"
	"syscall"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/claudeshim"
)

func main() {
	cwd, err := os.Getwd()
	if err != nil {
		fmt.Fprintf(os.Stderr, "claude: %v\n", err)
		os.Exit(1)
	}

	// SIGHUP is what a killed tmux session sends the pane's process, SIGTERM what a stopping pod
	// sends, SIGINT what a hand at the pane sends: each ends an interactive run through the same path
	// as stdin's EOF, so the status file the session holds is removed rather than left claiming a
	// session that no longer runs. Only an interactive run installs the handler: a headless one keeps
	// SIGTERM's default disposition, which is how the engine's Kill ends it before its grace window
	// expires (worker/internal/headless/process.go).
	var interrupt chan struct{}
	if claudeshim.Interactive(os.Args) {
		interrupt = make(chan struct{})
		signals := make(chan os.Signal, 1)
		signal.Notify(signals, syscall.SIGHUP, syscall.SIGTERM, syscall.SIGINT)
		go func() {
			<-signals
			// One signal interrupts the run; the handler then steps aside so a second ends the
			// process outright — what a run wedged in a hook (the worker's own is a curl loop with
			// no per-attempt bound) needs before the pod's grace period does it with SIGKILL.
			signal.Reset(syscall.SIGHUP, syscall.SIGTERM, syscall.SIGINT)
			close(interrupt)
		}()
	}

	os.Exit(claudeshim.Run(claudeshim.Options{
		Args:                os.Args,
		Stdin:               os.Stdin,
		Stdout:              os.Stdout,
		Stderr:              os.Stderr,
		Env:                 os.Environ(),
		Cwd:                 cwd,
		Pid:                 os.Getpid(),
		ManagedSettingsPath: claudeshim.DefaultManagedSettingsPath,
		Interrupt:           interrupt,
	}))
}
