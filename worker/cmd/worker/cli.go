package main

import (
	"log/slog"
	"os"
	"path/filepath"

	"github.com/spf13/cobra"

	"github.com/pvginkel/KubeCoder/worker/internal/cexec"
	"github.com/pvginkel/KubeCoder/worker/internal/sessioncli"
)

// exit is the single exit-code seam used at every exit site (the two main() arms, the cexec
// symlink short-circuit, and every action-command RunE). Tests override it to capture the code
// instead of terminating the test binary. This is the ONLY exit mechanism in the worker CLI; the
// typed-error route is deliberately not used (a serve runtime failure must stay exit 1, never
// collapse into cobra's generic error→exit path).
var exit = os.Exit

// runServe / startSession / reconnect / attachSession / cexecRun are package-level seams over the
// underlying implementations, so the command tree's RunE wiring is unit-testable without real
// tmux/network/k8s: a test swaps the seam for a fake that records its inputs or returns a scripted
// exit code.
var (
	runServe      = run
	startSession  = sessioncli.StartSession
	reconnect     = sessioncli.Reconnect
	attachSession = sessioncli.Attach
	cexecRun      = cexec.Run
	cexecDeps     = cexec.NewDeps
)

// isCexecSymlink reports whether the binary was invoked through the slice-017 `cexec` symlink
// (basename of argv[0] is `cexec`). This is checked BEFORE cobra construction/resolution (WK-07):
// the symlink argv carries the container as the first arg after argv[0], with no `worker`/`cexec`
// command token, so cobra would misresolve it.
func isCexecSymlink(argv0 string) bool {
	return filepath.Base(argv0) == "cexec"
}

// newRootCmd builds the worker command tree. It is a PURE constructor — it wires RunE to the
// package-level seams and touches no real bind/tmux/k8s, so the registration, resolution, help
// rendering, and exit-code mapping are all unit-testable. The taxonomy: action verbs that need
// arguments or compose live under a category (`session`); a category parent with no members yet
// (`env`) is registered visible for future growth; `serve` and `cexec` are vetted top-level verbs;
// help is cobra's built-in.
func newRootCmd() *cobra.Command {
	root := &cobra.Command{
		Use:   "worker",
		Short: "KubeCoder in-pod worker: the env server plus its connect/exec CLIs",
		Long: "worker is the in-pod KubeCoder agent. With no command it prints this help; `serve` runs " +
			"the env server, and the session/env categories plus cexec are the operator- and " +
			"extension-invocable connect/exec entrypoints.",
		// Bare `worker` prints help and exits 0 — it must NEVER start the service (the old footgun).
		// Leaving RunE nil makes cobra render help for the bare invocation and return nil.
		SilenceErrors: false, // keep cobra's default error+usage print for an unknown command (WK-04).
		SilenceUsage:  false,
	}

	root.AddCommand(
		newServeCmd(),
		newSessionCmd(),
		newEnvCmd(),
		newCexecCmd(),
	)
	return root
}

// newServeCmd builds the `serve` command: a thin RunE over run(). A run() error maps to exit 1
// EXPLICITLY (never cobra's generic error→exit, which would be ambiguous with a usage 2). A serve
// success blocks until SIGTERM, then run() returns nil and the process exits 0 (unreachable in
// practice but correct).
func newServeCmd() *cobra.Command {
	return &cobra.Command{
		Use:           "serve",
		Short:         "Run the worker env server (the default startup the binary performs in-pod)",
		Args:          cobra.NoArgs,
		SilenceErrors: true,
		SilenceUsage:  true,
		RunE: func(cmd *cobra.Command, args []string) error {
			if err := runServe(); err != nil {
				slog.Error("worker failed", "error", err)
				exit(1)
			}
			return nil
		},
	}
}

// newSessionCmd builds the `session` category: bare `worker session` reconnects (its own RunE),
// while `create`/`reconnect`/`attach` are real subcommands. `Args: cobra.NoArgs` on the parent is
// load-bearing: with a RunE present, cobra would otherwise treat an unmatched first token
// (`worker session bogus`) as a positional arg and silently run Reconnect — NoArgs trips it into a
// usage error (exit 2) instead, matching root-level unknown-command behaviour. Bare `worker
// session` (zero args) still hits the parent RunE → Reconnect.
func newSessionCmd() *cobra.Command {
	// The session parent does NOT silence errors/usage: its `Args: cobra.NoArgs` turns a stray
	// `worker session bogus` into a usage error that cobra must print (error + usage to stderr) on
	// its way to the §main usage→2 arm — matching root-level unknown-command behaviour. Its bare
	// RunE always exits and returns nil, so there is no runtime error for cobra to double-print.
	session := &cobra.Command{
		Use:   "session",
		Short: "Connect to Claude sessions (reconnect picker / start / attach)",
		Long:  "session groups the worker's connect verbs. Bare `worker session` opens the reconnect picker.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(reconnect(sessioncli.NewDeps()))
			return nil
		},
	}

	session.AddCommand(
		&cobra.Command{
			Use:           "create",
			Short:         "Start a fresh session in the current directory and attach",
			Args:          cobra.NoArgs,
			SilenceErrors: true,
			SilenceUsage:  true,
			RunE: func(cmd *cobra.Command, args []string) error {
				exit(startSession(sessioncli.NewDeps()))
				return nil
			},
		},
		&cobra.Command{
			Use:           "reconnect",
			Short:         "Open the interactive session picker for the current directory",
			Args:          cobra.NoArgs,
			SilenceErrors: true,
			SilenceUsage:  true,
			RunE: func(cmd *cobra.Command, args []string) error {
				exit(reconnect(sessioncli.NewDeps()))
				return nil
			},
		},
		&cobra.Command{
			Use:           "attach <name>",
			Short:         "Non-interactively attach to a named live session (never creates one)",
			SilenceErrors: true,
			SilenceUsage:  true,
			// No Args validator: Attach owns the positional-count check (exit 2 with its own message),
			// so its codes/messages stay unchanged across the migration.
			RunE: func(cmd *cobra.Command, args []string) error {
				exit(attachSession(sessioncli.NewAttachDeps(), args))
				return nil
			},
		},
	)
	return session
}

// newEnvCmd builds the `env` category parent: visible in root help with a one-line summary, but
// memberless for now (slices 039/052 add `env sync`/`env rename` as one-row registrations). With no
// RunE and no subcommands it is a non-runnable parent, so bare `worker env` — and any `worker env
// <token>` while it stays memberless — renders its help and exits 0 (cobra renders help BEFORE an
// Args validator would run, so a validator here would be dead code; no AC governs a stray token
// under the empty category, and the memberless help is the intended landing). Once a member lands,
// `worker env <unknown>` resolves to cobra's unknown-subcommand error (exit 2) for free.
func newEnvCmd() *cobra.Command {
	return &cobra.Command{
		Use:   "env",
		Short: "Per-env operations (sync, rename — added in later slices)",
		Long:  "env groups per-environment operations. It has no subcommands yet; later slices add them.",
	}
}

// newCexecCmd builds the `cexec` command with DisableFlagParsing=true so pflag NEVER touches the
// post-`cexec` argv: a leading `-flag`, the `-s` form, and the `--` terminator all pass through
// verbatim to cexec.Run, where internal/cexec/grammar.go is the sole parser (WK-08). cobra also
// does not intercept `-h`/`--help` under DisableFlagParsing, so the Q2 leading-help is recognised
// inside grammar.go, not here. The Long renders cexec's single shared Usage() so `worker help
// cexec` matches the leading-help text.
func newCexecCmd() *cobra.Command {
	return &cobra.Command{
		Use:                "cexec <container> [-s | <command> [args…]]",
		Short:              "Exec into a sibling tool container in the same env pod",
		Long:               cexec.Usage(),
		DisableFlagParsing: true,
		SilenceErrors:      true,
		SilenceUsage:       true,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(cexecRun(cexecDeps(), args))
			return nil
		},
	}
}
