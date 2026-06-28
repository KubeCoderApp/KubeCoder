package main

import (
	"fmt"
	"log/slog"
	"os"
	"path/filepath"

	"github.com/spf13/cobra"

	"github.com/pvginkel/KubeCoder/worker/internal/cexec"
	"github.com/pvginkel/KubeCoder/worker/internal/sessioncli"
	"github.com/pvginkel/KubeCoder/worker/internal/synccli"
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
	smartSession  = sessioncli.SmartSession
	startSession  = sessioncli.StartSession
	reconnect     = sessioncli.Reconnect
	attachSession = sessioncli.Attach
	cexecRun      = cexec.Run
	cexecDeps     = cexec.NewDeps
	envSync       = synccli.Sync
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
// arguments or compose live under a category (`session`, `env`); `serve` and `cexec` are vetted
// top-level verbs; help is cobra's built-in.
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

// addTransportFlags registers the mutually-exclusive --attach/--no-attach bool flags on a session
// command (bare/create/reconnect, WK-16). MarkFlagsMutuallyExclusive makes cobra return a usage
// error (validated BEFORE RunE) when both are set, which main maps to exit 2.
func addTransportFlags(cmd *cobra.Command) {
	cmd.Flags().Bool("attach", false, "force an in-place tmux attach and suppress the open-session signal")
	cmd.Flags().Bool("no-attach", false, "signal the extension but never fall back to an in-place attach")
	cmd.MarkFlagsMutuallyExclusive("attach", "no-attach")
}

// transportOf resolves a command's --attach/--no-attach flags to a sessioncli.Transport. The flags
// are mutually exclusive (enforced by cobra before RunE), so at most one is set; neither => Auto.
func transportOf(cmd *cobra.Command) sessioncli.Transport {
	if v, _ := cmd.Flags().GetBool("attach"); v {
		return sessioncli.TransportAttach
	}
	if v, _ := cmd.Flags().GetBool("no-attach"); v {
		return sessioncli.TransportNoAttach
	}
	return sessioncli.TransportAuto
}

// addLaunchCwdFlag registers the --cwd local string flag on a CREATE-path session command (bare
// `session` and `session create` only, slice 050 / WK-05). It is NOT a persistent flag on the parent
// and is NOT registered on `reconnect`/`attach`, so `worker session reconnect --cwd` is cobra's
// unknown-flag usage error (exit 2).
func addLaunchCwdFlag(cmd *cobra.Command) {
	cmd.Flags().String("cwd", "", "force the launch directory and skip the folder picker (no validation; an absent flag shows the picker)")
}

// depsWithCwd builds the production Deps for a create-path command, threading the --cwd override:
// presence is detected via Flags().Changed("cwd") (so `--cwd ""` forces "" and an absent flag shows
// the picker), and the value is read verbatim (no CLI validation; the worker's ResolveLaunchCwd
// handles a bad path, D091).
func depsWithCwd(cmd *cobra.Command) sessioncli.Deps {
	cwd, _ := cmd.Flags().GetString("cwd")
	return sessioncli.NewDepsWithCwd(transportOf(cmd), cwd, cmd.Flags().Changed("cwd"))
}

// newSessionCmd builds the `session` category: bare `worker session` runs the smart default (its own
// RunE), while `create`/`reconnect`/`attach` are real subcommands. `Args: cobra.NoArgs` on the
// parent is load-bearing: with a RunE present, cobra would otherwise treat an unmatched first token
// (`worker session bogus`) as a positional arg and silently run the smart default — NoArgs trips it
// into a usage error (exit 2) instead, matching root-level unknown-command behaviour. Bare `worker
// session` (zero args) still hits the parent RunE → the smart default. The --attach/--no-attach
// transport flags are on bare/create/reconnect; `session attach` carries NEITHER (WK-11).
func newSessionCmd() *cobra.Command {
	// The session parent does NOT silence errors/usage: its `Args: cobra.NoArgs` (and the
	// both-transport-flags mutual-exclusion) turn a stray `worker session bogus` / `--attach
	// --no-attach` into a usage error that cobra must print (error + usage to stderr) on its way to
	// the §main usage→2 arm — matching root-level unknown-command behaviour. Its bare RunE always
	// exits and returns nil, so there is no runtime error for cobra to double-print.
	session := &cobra.Command{
		Use:   "session",
		Short: "Connect to Claude sessions (smart default / create / reconnect / attach)",
		Long:  "session groups the worker's connect verbs. Bare `worker session` runs the smart default (create / open / picker).",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(smartSession(depsWithCwd(cmd)))
			return nil
		},
	}
	addTransportFlags(session)
	addLaunchCwdFlag(session)

	create := &cobra.Command{
		Use:           "create",
		Short:         "Start a fresh session in the current directory and attach",
		Args:          cobra.NoArgs,
		SilenceErrors: true,
		SilenceUsage:  true,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(startSession(depsWithCwd(cmd)))
			return nil
		},
	}
	addTransportFlags(create)
	addLaunchCwdFlag(create)

	reconnectCmd := &cobra.Command{
		Use:           "reconnect",
		Short:         "Open the interactive session picker for the current directory",
		Args:          cobra.NoArgs,
		SilenceErrors: true,
		SilenceUsage:  true,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(reconnect(sessioncli.NewDeps(transportOf(cmd))))
			return nil
		},
	}
	addTransportFlags(reconnectCmd)

	session.AddCommand(
		create,
		reconnectCmd,
		&cobra.Command{
			Use:           "attach <name>",
			Short:         "Non-interactively attach to a named live session (never creates one)",
			SilenceErrors: true,
			SilenceUsage:  true,
			// No Args validator: Attach owns the positional-count check (exit 2 with its own message),
			// so its codes/messages stay unchanged across the migration. No transport flags (WK-11).
			RunE: func(cmd *cobra.Command, args []string) error {
				exit(attachSession(sessioncli.NewAttachDeps(), args))
				return nil
			},
		},
	)
	return session
}

// newEnvCmd builds the `env` category parent: visible in root help with a one-line summary, with the
// `sync` self-action as its first member (slice 052 adds `rename`). It STAYS a plain parent (no
// RunE, no Args validator), so bare `worker env` and any `worker env <unknown>` render the env help
// (now listing `sync`) and exit 0 — a plain parent with subcommands but no RunE/Args does not error
// on a stray token (verified against cobra v1.9.1; exit-2-on-stray requires the session parent's
// Args:NoArgs+RunE, which env deliberately does not add).
func newEnvCmd() *cobra.Command {
	env := &cobra.Command{
		Use:   "env",
		Short: "Per-env operations (sync — rename added in a later slice)",
		Long:  "env groups per-environment operations. `sync` reconciles this pod's own env via the controller.",
	}
	env.AddCommand(newEnvSyncCmd())
	return env
}

// newEnvSyncCmd builds `worker env sync`: the in-pod self-action that reconciles this pod's OWN env
// by calling surface ① with the per-env self-action token (D101). It validates `--mode` itself —
// an invalid value is a usage error (exit 2) raised BEFORE any config load or network call, so the
// usage-2 path stays entirely in the cli/exit layer — then surfaces synccli.Sync's own integer code
// (0/1/3/4/5) verbatim through the `exit` seam, like the session subcommands.
func newEnvSyncCmd() *cobra.Command {
	var mode string
	cmd := &cobra.Command{
		Use:           "sync",
		Short:         "Reconcile this env to its current manifest via the controller",
		Long:          "sync reconciles this pod's own environment to its on-disk manifest by calling the controller's sync API with this env's self-action token. --mode selects the sync mode (safe-sync default).",
		Args:          cobra.NoArgs,
		SilenceErrors: true,
		SilenceUsage:  true,
		RunE: func(cmd *cobra.Command, args []string) error {
			switch mode {
			case synccli.ModeSafe, synccli.ModePartial, synccli.ModeFull:
			default:
				fmt.Fprintf(cmd.ErrOrStderr(), "invalid --mode %q: want one of %s|%s|%s\n",
					mode, synccli.ModeSafe, synccli.ModePartial, synccli.ModeFull)
				exit(2)
				return nil
			}
			exit(envSync(synccli.NewDeps(), mode))
			return nil
		},
	}
	cmd.Flags().StringVar(&mode, "mode", synccli.ModeSafe, "sync mode: safe-sync | partial-sync | full-sync")
	return cmd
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
