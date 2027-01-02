package main

import (
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"

	"github.com/spf13/cobra"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/catalogcli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/cexec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/envcheckcli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/envdescribecli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/execsock"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/kaniko"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/lifecyclecli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/manual"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/projectcli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/renamecli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sessioncli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setup"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/statuscli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/timercli"
)

// exit is the single exit-code seam used at every exit site (the dispatch arms, the cexec symlink
// short-circuit, and every action-command RunE). Tests override it to capture the code instead of
// terminating the test binary. This is the ONLY exit mechanism in the worker; the typed-error route
// is deliberately not used for the daemon path — the `worker`-name arm in dispatch maps a run()
// error to exit 1 directly, so a serve runtime failure must stay exit 1 and never collapse into
// cobra's generic error→exit path.
var exit = os.Exit

// runServe / connectSession / attachSession / cexecRun are package-level seams over the underlying
// implementations, so the command tree's RunE wiring is unit-testable without real tmux/network/k8s:
// a test swaps the seam for a fake that records its inputs or returns a scripted exit code.
var (
	runServe = run
	// runExecDaemon is the `cexecd` arm's seam (slice 125): the in-pod exec daemon a tool sidecar
	// runs as its container command, binding the socket path passed as its single argument.
	runExecDaemon = execsock.RunDaemon
	// runBuildDaemon is the `kanikod` arm's seam: the image builder's daemon, binding the socket path
	// passed as its first argument and taking every remaining one as an executor flag.
	runBuildDaemon = execsock.RunBuildDaemon
	// runSandboxInit is the box init's seam: it returns only when the boxed command never ran.
	runSandboxInit = sandbox.RunInit
	// runPolicyRender is the `renderpolicy` arm's seam: the managed policy render an init container
	// runs before the dev container starts. It returns no code — the render's outcome is what it
	// leaves in the policy directory.
	runPolicyRender = func(out io.Writer) {
		setup.RunPolicyRender(config.DefaultManagedClaudeMdDir, config.Environ(), out)
	}
	// kanikoRun / kanikoDeps are the `kaniko` symlink's seams: the image builder's client, taking the
	// executor arguments verbatim after argv[0].
	kanikoRun  = kaniko.Run
	kanikoDeps = kaniko.NewDeps
	// connectSession is the ONE interactive connect entrypoint: bare `kc session` plus its
	// --new/--ui modes, which the RunE resolves into the sessioncli.ConnectMode it passes here.
	connectSession = sessioncli.Connect
	attachSession  = sessioncli.Attach
	cexecRun       = cexec.Run
	cexecDeps      = cexec.NewDeps
	// The two request-less lifecycle self-actions (slice 152): `kc env restart` applies this env's
	// config by recreating its pod, `kc env stop` stops it. Both share lifecyclecli's Deps.
	envRestart = lifecyclecli.Restart
	envStop    = lifecyclecli.Stop
	envRename  = renamecli.Rename
	// envCheck is the `kc env check` seam (slice 253): restart's composition check on a file, which
	// restarts nothing.
	envCheck     = envcheckcli.Check
	envCheckDeps = envcheckcli.NewDeps
	// envDescribe is the `kc env describe` seam (slice 089): the read-only per-env rundown that joins
	// the worker's local instruction fields with the controller self-read, mapped to its *cli decision
	// function like the other env verbs so registration + flag plumbing is unit-testable with a fake.
	envDescribe     = envdescribecli.Run
	envDescribeDeps = envdescribecli.NewDeps
	projectRun      = projectcli.RunVerb
	projectList     = projectcli.RunList
	projectInfo     = projectcli.RunInfo
	projectDeps     = projectcli.NewDeps

	// The two vetted top-level introspection verbs (slice 089): `kc catalog` (token-less catalog
	// read) and `kc status` (system-health check). Each maps its cobra RunE to a *cli decision
	// function via a package-level seam, like the project verbs, so registration + flag plumbing is
	// unit-testable with a fake.
	catalogRun  = catalogcli.Run
	catalogDeps = catalogcli.NewDeps
	statusRun   = statuscli.Run
	statusDeps  = statuscli.NewDeps

	// sandboxHookRun is `kc sandbox-hook`'s seam: the write-scope hook a boxed headless turn runs.
	sandboxHookRun = sandbox.RunHook

	// The `kc timer` verbs (slice 228): this env's project's timers over the env-scoped routes.
	timerCreate = timercli.Create
	timerList   = timercli.List
	timerDelete = timercli.Delete
	timerDeps   = timercli.NewDeps

	// The headless-drive subcommand seams (slice 075): each maps a `kc session` verb to its
	// sessioncli decision function so the registration/flag-plumbing is unit-testable with a fake.
	// `send` uses driveSendDeps (a signal channel installed); the rest use driveDeps (none).
	// The `kc session list` seam (slice 087). It is NOT a drive verb: it reads the localhost session
	// list (localclient.Client) rather than the drive surface, so it carries its own read-only seam
	// set (listDeps -> ListDeps: Client/Out/Err/Now) instead of driveDeps.
	listSessions = sessioncli.List
	listDeps     = sessioncli.NewListDeps

	createHeadlessSession = sessioncli.CreateHeadless
	sendSession           = sessioncli.Send
	interruptSession      = sessioncli.Interrupt
	statusSession         = sessioncli.Status
	endSession            = sessioncli.End
	driveDeps             = sessioncli.NewDriveDeps
	driveSendDeps         = sessioncli.NewSendDeps
)

// isCexecSymlink reports whether the binary was invoked through the slice-017 `cexec` symlink
// (basename of argv[0] is `cexec`). This is checked BEFORE cobra construction/resolution (WK-07):
// the symlink argv carries the container as the first arg after argv[0], with no `worker`/`cexec`
// command token, so cobra would misresolve it. It is an exact `==`, so the `cexecd` daemon name
// (which shares the prefix) can never fall into the client arm.
func isCexecSymlink(argv0 string) bool {
	return filepath.Base(argv0) == "cexec"
}

// execDaemonName is the invocation name that selects the tool-sidecar exec daemon (D125). It is the
// argv[0] the pod composer authors as a tool container's command, with the socket path to bind as
// its single argument.
const execDaemonName = "cexecd"

// isExecDaemonInvocation reports whether argv selects the exec daemon: basename(argv[0]) is EXACTLY
// `cexecd`. Exact, like the `worker` match, so an unknown basename can never fall through to a
// daemon. An empty argv (only reachable from a test) is not the daemon.
func isExecDaemonInvocation(argv []string) bool {
	if len(argv) == 0 {
		return false
	}
	return filepath.Base(argv[0]) == execDaemonName
}

// kanikoClientName is the invocation name that selects the image builder's CLIENT — the dev
// container's `kaniko` symlink, the second of the two argv[0] modes this image ships for the builder.
const kanikoClientName = "kaniko"

// isKanikoSymlink reports whether the binary was invoked through the `kaniko` symlink. Like
// isCexecSymlink this is checked BEFORE cobra: the symlink argv carries executor flags with no
// command token, so cobra would misresolve them and an unknown basename would otherwise fall into the
// `kc` tree. It is an exact `==`, so the `kanikod` daemon name can never fall into the client arm.
func isKanikoSymlink(argv0 string) bool {
	return filepath.Base(argv0) == kanikoClientName
}

// buildDaemonName is the invocation name that selects the image builder's daemon. The composer
// authors it as the builder container's command, off the worker ImageVolume the dev container's
// client comes from, with the socket path to bind and the chart's executor flags as its arguments.
const buildDaemonName = "kanikod"

// isBuildDaemonInvocation reports whether argv selects the build daemon: basename(argv[0]) is EXACTLY
// `kanikod`, on the same terms as the other two daemon matches.
func isBuildDaemonInvocation(argv []string) bool {
	if len(argv) == 0 {
		return false
	}
	return filepath.Base(argv[0]) == buildDaemonName
}

// isSandboxInitInvocation reports whether argv selects the write-scope box's init:
// basename(argv[0]) is EXACTLY sandbox.InitName, the argv[0] sandbox.Start composes. No symlink ships
// under that name. An empty argv (only reachable from a test) is not the init.
func isSandboxInitInvocation(argv []string) bool {
	if len(argv) == 0 {
		return false
	}
	return filepath.Base(argv[0]) == sandbox.InitName
}

// policyRenderName is the invocation name that selects the managed policy render. The composer
// authors it as an init container's command, off the worker ImageVolume, with no arguments.
const policyRenderName = "renderpolicy"

// isPolicyRenderInvocation reports whether argv selects the managed policy render: basename(argv[0])
// is EXACTLY `renderpolicy`. An empty argv (only reachable from a test) is not the render.
func isPolicyRenderInvocation(argv []string) bool {
	if len(argv) == 0 {
		return false
	}
	return filepath.Base(argv[0]) == policyRenderName
}

// newRootCmd builds the `kc` connect/exec command tree (the user-facing CLI; the daemon is reached
// only via the `worker` invocation name, not this tree). It is a PURE constructor — it wires RunE to
// the package-level seams and touches no real bind/tmux/k8s, so the registration, resolution, help
// rendering, and exit-code mapping are all unit-testable. The taxonomy: action verbs that need
// arguments or compose live under a category (`session`, `env`, `project`); `cexec`, `catalog`,
// `status` and `sandbox-hook` are the vetted top-level verbs (a whole-system read, a transport, or a
// hook Claude Code runs — neither per-env nor per-session); help is cobra's built-in. The root name is the hardcoded literal `kc`, not derived
// from argv[0],
// so help always reads `kc` regardless of how the CLI was invoked.
//
// NO command in this tree sets SilenceErrors/SilenceUsage (slice 081): a rejection cobra raises
// itself — an unknown command, an unknown/bad flag, an Args-validator failure — must ALWAYS print its
// diagnostic rather than exit 2 with zero output. Two invariants follow and are load-bearing:
//   - Every action RunE surfaces its code through the `exit` seam and then returns NIL. A non-nil RunE
//     return would now make cobra append a usage block after the command's own message; the commands
//     that report an error themselves (an unrecognised `--output` value, `create-headless`'s malformed --env,
//     `session attach`'s positional count, cexec's grammar) rely on that nil to stay quiet.
//   - Production sets NO out/err writer on the root (neither here nor in dispatch), so cobra's error
//     line (ErrOrStderr) AND its usage block (OutOrStderr — the root's OUT writer) both fall back to
//     os.Stderr, while the help path (OutOrStdout) still renders to os.Stdout. Do not SetOut the root
//     to stderr to "align" the two: that would divert every help render to stderr.
func newRootCmd() *cobra.Command {
	root := &cobra.Command{
		Use:   "kc",
		Short: "KubeCoder in-pod connect/exec CLI",
		Long: "kc is the in-pod KubeCoder user CLI. With no command it prints this help; the session/env " +
			"categories plus cexec are the operator- and extension-invocable connect/exec entrypoints. " +
			"(The env daemon itself runs under the `worker` invocation name, not from this tree.)",
		// Bare `kc` prints help and exits 0 — it must NEVER start the service (the footgun-guard, D125).
		// Leaving RunE nil makes cobra render help for the bare invocation and return nil.
	}

	// The manual pointer rides cobra's DEFAULT usage template, extended — not a forked copy of it, so a
	// cobra upgrade's help layout still reaches us. One template on the ROOT covers the whole tree:
	// cobra resolves a command's usage (and help) template by walking up to its parent when unset, and
	// every help render ends with the usage string — so bare `kc`, `kc help`, `kc --help`, `kc <cmd>
	// --help`, a bare category, AND the usage block cobra prints on a usage error (exit 2) all carry
	// the footer, from this one line.
	//
	// The single help surface this template cannot reach is `kc cexec -h`, whose `-h` never reaches
	// cobra (DisableFlagParsing, WK-08): internal/cexec's grammar prints that help — and appends the
	// SAME footer — itself. Note cexec's Long must stay footer-free, or `kc help cexec` (which
	// renders the Long AND this usage block) would print it twice.
	//
	// The pointer is a function of the pod environment (manual.EnvVar) and is omitted entirely when
	// the pod carries no manual URL — a pod composed by an older controller renders help without it.
	root.SetUsageTemplate((&cobra.Command{}).UsageTemplate() + manual.FooterFromEnv())

	root.AddCommand(
		newSessionCmd(),
		newEnvCmd(),
		newProjectCmd(),
		newCatalogCmd(),
		newTopStatusCmd(),
		newSandboxHookCmd(),
		newTimerCmd(),
		newCexecCmd(),
	)
	return root
}

// addTransportFlags registers the mutually-exclusive --attach/--no-attach bool flags on the `session`
// command (WK-16). They combine with every connect mode — bare, --new and --ui alike.
// MarkFlagsMutuallyExclusive makes cobra return a usage error (validated BEFORE RunE) when both are
// set, which main maps to exit 2.
func addTransportFlags(cmd *cobra.Command) {
	cmd.Flags().Bool("attach", false, "force an in-place tmux attach and suppress the open-session signal; requires a terminal")
	cmd.Flags().Bool("no-attach", false, "signal the extension but never fall back to an in-place attach")
	cmd.MarkFlagsMutuallyExclusive("attach", "no-attach")
}

// addConnectModeFlags registers the mutually-exclusive --new/--ui mode flags on `kc session`. They
// select which of the three interactive forms runs; neither set is the bare smart default. Like the
// transport pair, MarkFlagsMutuallyExclusive turns both-at-once into a cobra usage error raised
// BEFORE RunE, which main maps to exit 2 — no rejection is silent.
func addConnectModeFlags(cmd *cobra.Command) {
	cmd.Flags().Bool("new", false, "always create a fresh session; never reuse a live one, never show the picker")
	cmd.Flags().Bool("ui", false, "always show the two-tab picker (New | Reconnect); requires a terminal")
	cmd.MarkFlagsMutuallyExclusive("new", "ui")
}

// connectModeOf resolves the --new/--ui flags to a sessioncli.ConnectMode. They are mutually
// exclusive (enforced by cobra before RunE), so at most one is set; neither => the smart default.
func connectModeOf(cmd *cobra.Command) sessioncli.ConnectMode {
	if v, _ := cmd.Flags().GetBool("new"); v {
		return sessioncli.ConnectNew
	}
	if v, _ := cmd.Flags().GetBool("ui"); v {
		return sessioncli.ConnectUI
	}
	return sessioncli.ConnectAuto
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

// addLaunchCwdFlag registers the --cwd local string flag on `kc session` (slice 050 / WK-05). It is
// NOT a persistent flag on the parent and is NOT registered on `attach`, so `kc session attach --cwd`
// is cobra's unknown-flag usage error (exit 2).
//
// Its help text is rendered verbatim into the generated CLI reference, so it states what the flag
// actually does on each mode: it is the directory a CREATE launches in (bare's create arm and
// `--new`), resolved against the caller's shell cwd when relative, and under `--ui` it is the folder
// the New tab is aimed at.
//
// "points the New tab at that folder" is deliberately weaker than "pre-selects it": the tab
// pre-selects the target only where it differs from the folder the operator is standing in, so
// `--cwd .` aims at the same folder and changes no highlight (CT-09, buildFolderEntries).
func addLaunchCwdFlag(cmd *cobra.Command) {
	cmd.Flags().String("cwd", "", "launch a new session in this directory instead of the current one (a relative path resolves against the current directory; not validated); under --ui it points the New tab at that folder rather than at the current one")
}

// addOmitCurrentFolderFlag registers the --omit-current-folder bool flag on `kc session` (R2). It
// carries NO mutual exclusion — unlike the --attach/--no-attach and --new/--ui pairs — and composes
// with --cwd: the row it suppresses keys on the target resolving to the pwd, so `--cwd .` is
// suppressed exactly like no flag at all.
//
// Its help text is rendered verbatim into the generated CLI reference, so it names the row it drops
// rather than the tab it appears on.
func addOmitCurrentFolderFlag(cmd *cobra.Command) {
	cmd.Flags().Bool("omit-current-folder", false, "leave the current-folder row off the picker's New tab, offering only the configured and discovered launch folders")
}

// sessionDeps builds the production Deps for the `session` command, threading the two flags the
// command owns.
//
// --cwd: presence is detected via Flags().Changed("cwd") (so `--cwd ""` forces "" → the env.cwd
// default, and an absent flag means "no override"), and the value is read as given. sessioncli
// resolves a RELATIVE value against the caller's process working directory before it leaves the CLI
// (Deps.resolvedLaunchCwd) — the flag is shell-cwd-relative, unlike the New tab's /work-relative
// candidates. Existence is still NOT validated here; the worker's ResolveLaunchCwd + launch-time
// fallback handle a bad path (D091).
//
// --omit-current-folder: a plain bool, read by value alone — an unset bool and an explicit
// `=false` mean the same thing, so it needs no Changed() probe.
func sessionDeps(cmd *cobra.Command) sessioncli.Deps {
	cwd, _ := cmd.Flags().GetString("cwd")
	omit, _ := cmd.Flags().GetBool("omit-current-folder")
	return sessioncli.NewConnectDeps(transportOf(cmd), cwd, cmd.Flags().Changed("cwd"), omit)
}

// checkOutputValue validates one carrier's `--output` value; every command in the tree that carries
// the flag calls it, so the accepted set cannot drift per verb. That set is exactly `human`, `json`,
// and the flag absent — an explicitly given `--output=""` included, which is why this is a plain
// string switch on the value and no carrier probes Flags().Changed("output").
//
// An unrecognised value is the COMMAND's own usage rejection: one line
// on the err writer, exit 2 through the seam, and NO usage block — so a caller that gets false must
// `return nil` from its RunE rather than an error, or cobra appends usage to it.
func checkOutputValue(cmd *cobra.Command, output string) bool {
	switch output {
	case "", outputHuman, outputJSON:
		return true
	}
	fmt.Fprintf(cmd.ErrOrStderr(), "invalid --output %q: want one of %s|%s\n", output, outputHuman, outputJSON)
	exit(2)
	return false
}

// The two accepted `--output` values. `human` is also what the flag ABSENT means, so only `json` is
// ever compared against at a carrier site.
const (
	outputHuman = "human"
	outputJSON  = "json"
)

// outputFlagUsage is the one help string every `--output` carrier registers, naming the accepted
// values verbatim: the flag is validated now, so the help must not suggest a value that rejects.
const outputFlagUsage = "output format: human (default) or json"

// newSessionCmd builds the `session` category: `kc session` itself IS the interactive connect verb
// (its own RunE, with --new/--ui selecting the mode), while `attach`, `list` and the headless-drive
// verbs are real subcommands. `Args: cobra.NoArgs` on the parent is load-bearing twice over: with a
// RunE present, cobra would otherwise treat an unmatched first token as a positional arg and silently
// connect — NoArgs trips `kc session bogus` into a usage error (exit 2) instead, matching root-level
// unknown-command behaviour, and it is also what turns the retired `kc session create` /
// `kc session reconnect` into that same usage error now that they are gone. Bare `kc session` (zero
// args) still hits the parent RunE. The --attach/--no-attach transport flags and the --new/--ui mode
// flags are on `session`; `session attach` carries NONE of them (WK-11).
func newSessionCmd() *cobra.Command {
	// The parent's `Args: cobra.NoArgs` (and the two mutual exclusions) turn a stray `kc session
	// bogus` / `--attach --no-attach` / `--new --ui` into a cobra usage error — the error line plus
	// the usage block — on its way to the dispatch usage→2 arm. Its RunE always exits through the
	// `exit` seam and returns nil, so there is no runtime error for cobra to append usage to.
	session := &cobra.Command{
		Use:   "session",
		Short: "Connect to Claude sessions (smart default / --new / --ui picker / attach)",
		Long: "session groups the connect verbs. Bare `kc session` is the smart default: on a terminal it " +
			"opens the picker on its Reconnect tab when the current directory holds a session to reuse, " +
			"and otherwise creates one (in --cwd when given, else here); without a terminal it always " +
			"creates. --new always creates; --ui always opens the two-tab New | Reconnect picker and " +
			"needs a terminal. `attach <name>` attaches to one exact live session, never creates, and " +
			"needs a terminal too; `list` prints every session of both kinds.",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(connectSession(sessionDeps(cmd), connectModeOf(cmd)))
			return nil
		},
	}
	addTransportFlags(session)
	addConnectModeFlags(session)
	addLaunchCwdFlag(session)
	addOmitCurrentFolderFlag(session)

	session.AddCommand(
		&cobra.Command{
			Use:   "attach <name>",
			Short: "Non-interactively attach to a named live session (never creates one); requires a terminal",
			Long: "attach attaches this process to the one live session called <name> and never creates: it " +
				"waits up to ten seconds for a session that is coming back and attaches the moment it " +
				"appears, and a name no live interactive session carries by then is refused, not started. " +
				"It requires a terminal — without one it refuses before attaching anything and the session " +
				"is left untouched.",
			// No Args validator: Attach owns the positional-count check (exit 2 with its own message),
			// so its codes/messages stay unchanged across the migration — and, because RunE still returns
			// nil, cobra appends no usage block to it. A bad FLAG is still cobra's own usage error.
			// No transport flags (WK-11).
			//
			// Completion offers INTERACTIVE sessions only — the liveness check is tmux-only, so a
			// headless name could never attach — and labels the non-running ones, the tree's only
			// completion descriptions.
			ValidArgsFunction: sessionNameCompletion(contracts.SessionModeInteractive, attachPollLabel),
			RunE: func(cmd *cobra.Command, args []string) error {
				exit(attachSession(sessioncli.NewAttachDeps(), args))
				return nil
			},
		},
		newSessionListCmd(),
		newCreateHeadlessCmd(),
		newSendCmd(),
		newInterruptCmd(),
		newStatusCmd(),
		newEndCmd(),
	)
	return session
}

// newSessionListCmd builds `kc session list`: the plain, read-only, CROSS-KIND session list
// (CT-10/11/12) — human columns by default, a bare JSON array under --output=json, an unrecognised
// --output value its own exit-2 rejection via checkOutputValue (mirroring
// `kc project list` and `kc session status`). It lists BOTH kinds with a `mode` column; the
// headless-filtering the connect verbs apply is deliberately absent here (CT-11). It is whole-env
// introspection, so it takes NO positional: `Args: cobra.NoArgs` makes a stray arg AND an unknown
// flag a cobra usage error that PRINTS its error line plus the usage block (exit 2). It owns its
// exit code via the `exit` seam (0 success / 1 a list failure), like the other session verbs.
func newSessionListCmd() *cobra.Command {
	var output string
	cmd := &cobra.Command{
		Use:   "list",
		Short: "List every session, both kinds (name, mode, state, directory, last activity, title); --output=json emits a JSON array",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			if !checkOutputValue(cmd, output) {
				return nil
			}
			exit(listSessions(listDeps(), output == outputJSON))
			return nil
		},
	}
	cmd.Flags().StringVar(&output, "output", "", outputFlagUsage)
	_ = cmd.RegisterFlagCompletionFunc("output", outputValueCompletion)
	return cmd
}

// newCreateHeadlessCmd builds `kc session create-headless`: create a headless (programmatic) session
// and print its assigned name (CT-14). The create knobs are first-class flags threaded verbatim into
// the request (the worker's ResolveLaunchCwd resolves --cwd, not the CLI). The repeatable -e/--env
// NAME=VALUE flag passes env vars through to the spawned claude; a malformed token or a
// KUBECODER_-prefixed NAME is a usage error (exit 2) raised in the CLI layer BEFORE any
// request/network — and it is the only CLI-layer refusal here: --mcp-config has none, and the
// sandbox flags are the worker's to refuse, its cause printed. It owns its exit code via the `exit` seam (0 success / 1 failure), like the connect
// subcommands.
func newCreateHeadlessCmd() *cobra.Command {
	cmd := &cobra.Command{
		Use:   "create-headless",
		Short: "Create a headless (programmatic) Claude session and print its assigned name",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			envs, _ := cmd.Flags().GetStringArray("env")
			for _, kv := range envs {
				if reason := envTokenError(kv); reason != "" {
					fmt.Fprintf(cmd.ErrOrStderr(), "invalid --env %q: %s\n", kv, reason)
					exit(2)
					return nil
				}
			}
			exit(createHeadlessSession(driveDeps(), headlessCreateRequest(cmd)))
			return nil
		},
	}
	cmd.Flags().String("cwd", "", "launch directory (a relative path resolves against /work; a missing directory fails the spawn, or refuses a sandboxed create)")
	cmd.Flags().String("resume", "", "resume a prior session by its sessionId")
	cmd.Flags().String("agent", "", "the agent to drive")
	cmd.Flags().String("model", "", "the model to drive")
	cmd.Flags().String("reasoning-effort", "", "the reasoning-effort level")
	// StringArray (NOT StringSlice): a VALUE may legitimately contain `,` or `=`, so the value must
	// never comma-split. Repeatable; a NAME under the reserved KUBECODER_ prefix is refused here in
	// the CLI (envTokenError) and every other NAME passes through — the worker merges each token onto
	// the spawned env with the pass-through winning (CLAUDECODE stays stripped).
	cmd.Flags().StringArrayP("env", "e", nil, "pass an env var NAME=VALUE to the spawned claude (repeatable; merged onto the process env, pass-through wins; NAME must not begin with KUBECODER_)")
	cmd.Flags().Bool("disable-slash-commands", false, "pass --disable-slash-commands to the spawned claude")
	cmd.Flags().Bool("strict-mcp-config", false, "pass --strict-mcp-config to the spawned claude")
	cmd.Flags().Bool("enable-cross-session-messaging", false, "let the spawned claude take inbound messages from other sessions and discover them (off by default: inbound is refused and peer discovery denied)")
	// StringArray, like --env: a VALUE may be inline JSON (commas and `=` inside), so it must never
	// comma-split. Unvalidated here — a path and inline JSON are both legal, so claude judges the value.
	cmd.Flags().StringArray("mcp-config", nil, "pass an MCP config (a path or inline JSON) to the spawned claude as --mcp-config (repeatable; not validated here)")
	cmd.Flags().Bool("disable-fleet-admin", false, "spawn claude without the environment's fleetAdmin tools and their credential (no effect where the environment holds no fleetAdmin grant)")
	cmd.Flags().Bool("sandbox", false, "run every turn's claude in a write-scope box: $HOME, /tmp, the cwd and each --sandbox-writable-dir stay writable, every other mount is read-only (refused where the environment's pod was composed without a sandbox AppArmor profile: restart the environment once the deployment configures one)")
	// StringArray, like --env: a path may contain `,`.
	cmd.Flags().StringArray("sandbox-writable-dir", nil, "an absolute path to an existing directory the sandboxed claude may write (repeatable; implies --sandbox)")
	cmd.Flags().Bool("sandbox-ro-cwd", false, "make the cwd read-only to the sandboxed claude (implies --sandbox)")
	return cmd
}

// envTokenError reports why a -e/--env token is refused, or "" when it passes. Two rules: the token
// is a well-formed NAME=VALUE — an `=` with a non-empty NAME before it, where the VALUE may be empty
// (`NAME=`) and may itself contain `=` or `,` — and NAME does not begin with
// session.ReservedEnvPrefix, which the worker's create route refuses too.
func envTokenError(kv string) string {
	name, _, ok := strings.Cut(kv, "=")
	if !ok || name == "" {
		return "want NAME=VALUE with a non-empty NAME"
	}
	if strings.HasPrefix(name, session.ReservedEnvPrefix) {
		return "NAME must not begin with " + session.ReservedEnvPrefix + " (reserved for the environment's own variables)"
	}
	return ""
}

// headlessCreateRequest builds the create request from the flags, setting each nullable field ONLY
// when the flag was changed so an unset flag stays nil (the worker falls back to the env's configured
// default). Presence via Flags().Changed keeps `--cwd ""` meaningful (force the env.cwd default) and
// leaves the three repeatable lists empty when their flag was not supplied. The six boolean knobs
// have no unset state — absent is false — so they read straight off the flag set;
// --enable-cross-session-messaging is the one whose false makes the worker emit something (the
// refusal settings) rather than nothing.
func headlessCreateRequest(cmd *cobra.Command) contracts.HeadlessCreateRequest {
	var req contracts.HeadlessCreateRequest
	set := func(flag string, dst **string) {
		if cmd.Flags().Changed(flag) {
			v, _ := cmd.Flags().GetString(flag)
			*dst = &v
		}
	}
	set("cwd", &req.Cwd)
	set("resume", &req.Resume)
	set("agent", &req.Agent)
	set("model", &req.Model)
	set("reasoning-effort", &req.ReasoningEffort)
	if cmd.Flags().Changed("env") {
		req.Env, _ = cmd.Flags().GetStringArray("env")
	}
	req.DisableSlashCommands, _ = cmd.Flags().GetBool("disable-slash-commands")
	req.StrictMcpConfig, _ = cmd.Flags().GetBool("strict-mcp-config")
	req.EnableCrossSessionMessaging, _ = cmd.Flags().GetBool("enable-cross-session-messaging")
	if cmd.Flags().Changed("mcp-config") {
		req.McpConfig, _ = cmd.Flags().GetStringArray("mcp-config")
	}
	req.DisableFleetAdmin, _ = cmd.Flags().GetBool("disable-fleet-admin")
	req.Sandbox, _ = cmd.Flags().GetBool("sandbox")
	if cmd.Flags().Changed("sandbox-writable-dir") {
		req.SandboxWritableDirs, _ = cmd.Flags().GetStringArray("sandbox-writable-dir")
	}
	req.SandboxReadOnlyCwd, _ = cmd.Flags().GetBool("sandbox-ro-cwd")
	return req
}

// newSendCmd builds `kc session send <name>`: the SYNCHRONOUS send (CT-15). It takes exactly one
// positional (the session name — ExactArgs(1) makes a zero/extra-arg invocation a usage error, exit
// 2), reads the prompt from --prompt-file or stdin, and surfaces Send's own exit code (0 / 1 / 3 busy
// / 4 headless-only / 130 killed). It uses driveSendDeps so a SIGINT/SIGTERM fires an interrupt.
func newSendCmd() *cobra.Command {
	var promptFile, responseFile string
	var verbose bool
	cmd := &cobra.Command{
		Use:   "send <name>",
		Short: "Send a prompt to a headless session and stream its response synchronously",
		Args:  cobra.ExactArgs(1),
		// Headless-only completion, mirroring the verb's own rejection of an interactive target.
		ValidArgsFunction: sessionNameCompletion(contracts.SessionModeHeadless, nil),
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(sendSession(driveSendDeps(), args[0], promptFile, responseFile, verbose))
			return nil
		},
	}
	cmd.Flags().StringVar(&promptFile, "prompt-file", "", "read the prompt from this file (default: stdin)")
	cmd.Flags().StringVar(&responseFile, "response-file", "", "write the response to this file (default: stdout)")
	cmd.Flags().BoolVarP(&verbose, "verbose", "v", false, "stream condensed progress logs to stderr")
	return cmd
}

// newInterruptCmd builds `kc session interrupt <name>`: resolve a headless session's in-flight turn
// as interrupted (CT-06). Headless-only; ExactArgs(1) makes the wrong positional count a usage error.
func newInterruptCmd() *cobra.Command {
	return &cobra.Command{
		Use:   "interrupt <name>",
		Short: "Interrupt a headless session's in-flight turn",
		Args:  cobra.ExactArgs(1),
		// Headless-only completion, like `send`: an interactive target is rejected at run time.
		ValidArgsFunction: sessionNameCompletion(contracts.SessionModeHeadless, nil),
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(interruptSession(driveDeps(), args[0]))
			return nil
		},
	}
}

// newStatusCmd builds `kc session status <name>`: render the unified status for either kind (CT-29),
// human-readable by default, the StatusSnapshot contract shape under --output=json, an unrecognised
// --output value its own exit-2 rejection via checkOutputValue.
func newStatusCmd() *cobra.Command {
	var output string
	cmd := &cobra.Command{
		Use:   "status <name>",
		Short: "Show a session's status (both kinds); --output=json emits the raw snapshot",
		Args:  cobra.ExactArgs(1),
		// Both kinds complete: status acts on either, so nothing is filtered out.
		ValidArgsFunction: sessionNameCompletion(anySessionMode, nil),
		RunE: func(cmd *cobra.Command, args []string) error {
			if !checkOutputValue(cmd, output) {
				return nil
			}
			exit(statusSession(driveDeps(), args[0], output == outputJSON))
			return nil
		},
	}
	cmd.Flags().StringVar(&output, "output", "", outputFlagUsage)
	_ = cmd.RegisterFlagCompletionFunc("output", outputValueCompletion)
	return cmd
}

// newEndCmd builds `kc session end <name>`: tear a session down (both kinds, idempotent). ExactArgs(1)
// makes the wrong positional count a usage error.
func newEndCmd() *cobra.Command {
	return &cobra.Command{
		Use:   "end <name>",
		Short: "End a session (both kinds); idempotent",
		Args:  cobra.ExactArgs(1),
		// Both kinds complete: end acts on either, so nothing is filtered out.
		ValidArgsFunction: sessionNameCompletion(anySessionMode, nil),
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(endSession(driveDeps(), args[0]))
			return nil
		},
	}
}

// newEnvCmd builds the `env` category parent: visible in root help with a one-line summary, with
// `describe`, `rename`, `restart` and `stop` as its members. Bare `kc env` renders the env help on
// stdout and exits 0; a typo'd `kc env <unknown>` is the tree's resolved-command rejection instead —
// the error line plus this command's usage block, exit 2 — matching the `session` parent.
//
// `Args` and `RunE` are load-bearing TOGETHER, not separately: cobra's execute() returns
// flag.ErrHelp at its `!Runnable()` check BEFORE it reaches ValidateArgs (cobra v1.9.1), so NoArgs
// on a parent carrying no Run/RunE is never consulted. The RunE is what makes the parent runnable,
// which is also why it must render the bare-`kc env` help itself.
func newEnvCmd() *cobra.Command {
	env := &cobra.Command{
		Use:   "env",
		Short: "Per-env operations (check / describe / rename / restart / stop)",
		Long:  "env groups per-environment operations. `check` says whether a .kubecoder/config.yaml would compose, without restarting anything; `describe` prints a full rundown of this environment; `rename` changes its display name; `restart` applies its configuration by recreating its pod; `stop` stops it.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			return cmd.Help()
		},
	}
	env.AddCommand(newEnvCheckCmd(), newEnvDescribeCmd(), newEnvRenameCmd(), newEnvRestartCmd(), newEnvStopCmd())
	return env
}

// newEnvCheckCmd builds `kc env check <config.yaml>`: the composition check `kc env restart` runs
// before it stops anything, run on a file and nothing else. The controller owns the check; the verb
// sends the file's text with this env's self-action token and the repository the file belongs to.
// cobra.ExactArgs(1) makes a zero/extra-arg invocation a usage error (exit 2) raised BEFORE any
// config load, file read or network call. It surfaces envcheckcli.Check's own integer code
// (0/1/3/4/5) verbatim through the `exit` seam.
func newEnvCheckCmd() *cobra.Command {
	return &cobra.Command{
		Use:   "check <config.yaml>",
		Short: "Check that a .kubecoder/config.yaml composes, as kc env restart would, without restarting anything",
		Long: "check says whether a .kubecoder/config.yaml would compose, without restarting or changing any " +
			"environment. It sends the file to the controller with this env's self-action token, and the " +
			"controller runs the composition check kc env restart runs before it stops anything. A file " +
			"that composes passes, exit 0. A file that does not is refused with the reason restart would " +
			"give, the full composition error, exit 3. The file need not be this environment's own: it is " +
			"checked as the configuration of the repository it belongs to, the git checkout it sits in, " +
			"which that checkout's origin remote names as owner/Name. A clone of any repository can so be " +
			"checked before an environment restarts on it. A file in no git checkout, or in one whose " +
			"origin remote names no owner/Name repository, is refused with a message that says so, exit 1, " +
			"and nothing is sent. A restart can still be refused after a file passes: it also needs the " +
			"environment to be running and its node to have room, which check does not look at.",
		Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(envCheck(envCheckDeps(), args[0]))
			return nil
		},
	}
}

// newEnvDescribeCmd builds `kc env describe`: the read-only per-env rundown that JOINS the pod's own
// compose-time facts (the mounted env.json — the D147 blurbs, the ports, the composed services, the
// memory limit, the host and the DNS name, the image-builder flag and the three composed
// capabilities) with the controller's env self-read (`GET /environments/{envId}`, D184) via this
// env's self-action token, which supplies what is live and the repos the env's config.yaml declares
// now. Like the other read-only introspection verbs (`kc project list`, `kc catalog`) it takes
// `Args: cobra.NoArgs` — a stray positional AND an unknown flag are a cobra usage error (exit 2) —
// and owns its exit code via the `exit` seam (0 on render / 1 on a precondition / transport / auth /
// unexpected-status failure).
// `--output=json` swaps the human rundown for kc's own projected describe view (D186); the flag absent
// ⇒ the human rundown; an unrecognised value is its own exit-2 rejection via checkOutputValue.
func newEnvDescribeCmd() *cobra.Command {
	var output string
	cmd := &cobra.Command{
		Use:   "describe",
		Short: "Describe this env: its tool/service instructions joined with ports, endpoints, capabilities, status, mode, issues, memory limit, and declared repos; --output=json emits the projected view",
		Long: "describe gives a full rundown of THIS environment: the per-service/tool instruction blurbs " +
			"(what each tool or service is for, including any operator-authored dev credentials the blurb " +
			"carries), the service and application ports, each service's memory limit and the last " +
			"termination of its container, the host the env is reached at (its DNS name beside it under " +
			"--output=json), the memory limit, the image " +
			"builder where this pod carries one, capabilities (github / fleet-admin / capacity-exempt / " +
			"code-tunnel / samba / sshd), status, where pod-start setup stands, the environment's mode " +
			"(normal or recovery), its outstanding errors and " +
			"warnings, and the repos its .kubecoder/config.yaml declares (each one's URL, in-pod " +
			"checkout directory, whether it is shared, and its ref; the primary repo first). Everything " +
			"the pod was composed with is read from the pod's own mounted env file, which the controller " +
			"writes only just before creating the pod, so a config.yaml edit still waiting on a restart " +
			"is never reported as live; what the controller alone knows — status, the setup state, mode, " +
			"name, issues, " +
			"the code-tunnel and sshd states, and each service's readiness and last termination — is " +
			"self-read with this " +
			"env's self-action token. The repo list and the capacity exemption are self-read too, and they " +
			"are the exception: both are config.yaml as it stands now, so after an edit the repo list can " +
			"run ahead of a restart and list a repo the pod does not check out yet, and the exemption is " +
			"the one the controller's admission gate applies. When the primary repo's .kubecoder/config.yaml no " +
			"longer matches the hash the worker recorded as the pod started, the rundown warns above " +
			"issues that the file has changed and kc env restart applies it. Each container, and the " +
			"image volume mounted at .local, that the controller finds on an older image than its tag " +
			"resolves to in the registry now gets " +
			"one line there too, suggesting kc env restart; the registry is asked as describe runs, and " +
			"when it does not answer nothing is printed. A running environment is usable while its " +
			"pod-start setup still runs, so the status line of a running environment says where setup " +
			"stands: \"running, setting up\" with the step that is running, until the last step has " +
			"ended, whether or not an earlier one failed; then \"running\", or \"running, setup failed\" " +
			"when a step failed; and \"running, setup not reported yet\" before the worker's first " +
			"report. --output=json emits kc's own projected describe " +
			"view, the repos as repos: [{url, dir, shared, ref}], and carries neither warning. Its status " +
			"stays running, and its setup field is running, done, failed or not-reported.",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			if !checkOutputValue(cmd, output) {
				return nil
			}
			exit(envDescribe(envDescribeDeps(), output == outputJSON))
			return nil
		},
	}
	cmd.Flags().StringVar(&output, "output", "", outputFlagUsage)
	_ = cmd.RegisterFlagCompletionFunc("output", outputValueCompletion)
	return cmd
}

// newEnvRenameCmd builds `kc env rename <new name>`: the in-pod self-action that renames this
// pod's OWN env by calling surface ① with the per-env self-action token (D101), then waits for the
// new name to land in /run/kubecoder/env-name. cobra.ExactArgs(1) makes a zero/extra-arg invocation
// a usage error (exit 2) raised BEFORE any config load or network call; the single positional is
// passed through verbatim (EP-01 owns trim/clear/validation — D-A3). It surfaces renamecli.Rename's
// own integer code (0/1/3/4/5) verbatim through the `exit` seam.
func newEnvRenameCmd() *cobra.Command {
	return &cobra.Command{
		Use:   "rename <new name>",
		Short: "Rename this env's display name via the controller (clears it on a blank name)",
		Long:  "rename changes this pod's own environment display name by calling the controller's rename API with this env's self-action token, then waits for the new name to propagate to the in-pod prompt. The controller owns trimming/clearing/validation; a blank name clears the display name. Multi-word names must be quoted.",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(envRename(renamecli.NewDeps(), args[0]))
			return nil
		},
	}
}

// newEnvRestartCmd builds `kc env restart`: the in-pod self-action that applies this env's on-disk
// configuration by recreating its pod, calling surface ① with the per-env self-action token (D101).
// It takes NO flag and NO argument — there is nothing to choose — so `cobra.NoArgs` plus the absent
// flag set make every stray token a usage error (exit 2) before any config load or network call. The
// controller validates BEFORE it stops anything, so a refusal reaches this pod while it is still
// running and carries the composition error that explains it.
func newEnvRestartCmd() *cobra.Command {
	return &cobra.Command{
		Use:   "restart",
		Short: "Apply this env's configuration by recreating its pod (refusing, untouched, if it does not compose)",
		Long: "restart applies this pod's own environment configuration by calling the controller's restart API " +
			"with this env's self-action token. The controller re-reads .kubecoder/config.yaml and composes the " +
			"candidate BEFORE it stops anything: an invalid file is refused with the full composition error while " +
			"this pod keeps running, so the fix-and-retry loop never leaves the environment. On success the pod is " +
			"recreated, which ends this command's own session along with every other one in it.",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(envRestart(lifecyclecli.NewDeps()))
			return nil
		},
	}
}

// newEnvStopCmd builds `kc env stop`: the in-pod self-action that stops this env — and therefore
// this pod — over the same seam. It fires immediately: no prompt, no --yes and no --force, the shape
// every `kc env` verb has (the confirmation #553 asks for is the VS Code command's, where a dialog
// belongs).
func newEnvStopCmd() *cobra.Command {
	return &cobra.Command{
		Use:   "stop",
		Short: "Stop this environment (and with it this pod)",
		Long: "stop stops this pod's own environment by calling the controller's stop API with this env's " +
			"self-action token. The environment stays restartable from the bot, the MCP adapter or VS Code — but " +
			"nothing inside the pod survives it, this command's own session included. It fires immediately and " +
			"asks nothing.",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(envStop(lifecyclecli.NewDeps()))
			return nil
		},
	}
}

// newCexecCmd builds the `cexec` command with DisableFlagParsing=true so pflag NEVER touches the
// post-`cexec` argv: a leading `-flag`, the `-s` form, and the `--` terminator all pass through
// verbatim to cexec.Run, where internal/cexec/grammar.go is the sole parser (WK-08). cobra also
// does not intercept `-h`/`--help` under DisableFlagParsing, so the Q2 leading-help is recognised
// inside grammar.go, not here. The Long renders cexec's single shared Usage() so `kc help
// cexec` matches the leading-help text.
//
// With flag parsing disabled and no Args validator, cobra can raise NO error for `cexec` — every
// rejection is the grammar's own (its usage errors are exit 255, never the tree's usage 2), so the
// command carries no Silence* flags either: there is nothing for them to suppress.
func newCexecCmd() *cobra.Command {
	return &cobra.Command{
		Use:                "cexec <container> [-s | <command> [args…]]",
		Short:              "Exec into a sibling tool container in the same env pod",
		Long:               cexec.Usage(),
		DisableFlagParsing: true,
		// Completion offers the pod's tool sidecars for the container positional. It is the
		// completion-capable escape for the bare `cexec` entry point, which argv0 dispatch leaves
		// uncompletable; it offers candidates only, and changes nothing the grammar accepts.
		ValidArgsFunction: cexecContainerCompletion,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(cexecRun(cexecDeps(), args))
			return nil
		},
	}
}

// newCatalogCmd builds `kc catalog`: the token-less read of the controller's deploy-time catalog
// (services / toolchains / secret names / profiles) an operator uses to author config.yaml. It is a
// VETTED top-level verb (a whole-system read, neither per-env nor per-session; the binary-modes
// taxonomy). `--output=json` swaps the human columns for the catalog projection as JSON, mirroring
// `kc project list`; the flag absent ⇒ human columns; an unrecognised value is its own exit-2
// rejection via checkOutputValue. `Args: cobra.NoArgs` makes a stray positional
// AND an unknown flag a cobra usage error (exit 2). It owns its exit code via the `exit` seam (0 on
// render / 1 on a transport / decode / precondition failure).
func newCatalogCmd() *cobra.Command {
	var output string
	cmd := &cobra.Command{
		Use:   "catalog",
		Short: "List the deploy-time catalog (services, toolchains, secret names, profiles); --output=json emits JSON",
		Long: "catalog lists the deploy-time names needed to author .kubecoder/config.yaml — the services, " +
			"toolchains, secret names, and profiles the controller declares. It reads the controller's open " +
			"GET /catalog with NO token (KUBECODER_CONTROLLER_URL only), so it works even in a pod whose " +
			"self-action token is unset. A secret every environment already receives is marked with every " +
			"variable it arrives as, so it needs no secrets: entry. --output=json emits the catalog as JSON.",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			if !checkOutputValue(cmd, output) {
				return nil
			}
			exit(catalogRun(catalogDeps(), output == outputJSON))
			return nil
		},
	}
	cmd.Flags().StringVar(&output, "output", "", outputFlagUsage)
	_ = cmd.RegisterFlagCompletionFunc("output", outputValueCompletion)
	return cmd
}

// newTopStatusCmd builds the TOP-LEVEL `kc status`: the system-health check (the worker daemon is
// reachable, and the controller is reachable AND authenticated). It is a VETTED top-level verb,
// deliberately distinct from the per-session `kc session status <name>` registered under `session`:
// this one takes NO positional (`Args: cobra.NoArgs`), so both resolve. It prints a human-readable
// report and owns its exit code via the `exit` seam — 0 when BOTH checks pass, 1 when either fails
// (or a precondition is unset) — so a script can gate on it.
func newTopStatusCmd() *cobra.Command {
	return &cobra.Command{
		Use:   "status",
		Short: "Check system health: the worker daemon and the controller (reachable + authenticated)",
		Long: "status checks whether this environment is healthy: the worker daemon is reached with one loopback " +
			"probe of its /healthz, and the controller is reached and authenticated via this env's self-read. Both " +
			"checks always run and print; exit 0 when both pass, non-zero when either fails. The report also names " +
			"the environment's mode (normal or recovery) and its outstanding errors and warnings. The environment " +
			"line of a running environment says where pod-start setup stands: \"running, setting up\" with the " +
			"step that is running, until the last step has ended; then \"running\", or \"running, setup failed\" " +
			"when a step failed; and \"running, setup not reported yet\" before the worker's first report.",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(statusRun(statusDeps()))
			return nil
		},
	}
}

// newSandboxHookCmd builds the TOP-LEVEL `kc sandbox-hook`: the PreToolUse hook a boxed headless turn
// registers on its file tools (internal/headless, boxSettings). It is a VETTED top-level verb
// (cli-tree.md): Claude Code runs it, and it acts on no env and no named session. Its exit code is
// the hook contract's — 0 lets the call through, 2 denies it with the reason on stderr, 1 is a hook
// error the call runs past — so cobra's own usage rejection, also exit 2, reads as a denial; the
// registration passes no argument.
func newSandboxHookCmd() *cobra.Command {
	return &cobra.Command{
		Use:   sandbox.HookCommand,
		Short: "Refuse a file write outside this sandboxed session's write scope (the session's PreToolUse hook)",
		Long: "sandbox-hook is the PreToolUse hook a sandboxed headless session's claude runs before every Write, " +
			"Edit, MultiEdit and NotebookEdit call. It reads the hook payload on stdin and the session's write " +
			"scope from " + sandbox.ScopeEnvVar + ", and resolves the call's target as the kernel would: " +
			"against the session's cwd when relative, its symlinks followed. A target outside the scope is " +
			"refused before the call runs: exit 2, the reason on stderr naming the writable and read-only " +
			"roots, which claude hands the agent in place of the call's result. A target inside it exits 0 " +
			"with no output, and without the scope variable the command does nothing. The hook only tells the " +
			"agent the scope; the session's read-only mounts are what enforce it.",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(sandboxHookRun(cmd.InOrStdin(), cmd.ErrOrStderr(), os.Getenv(sandbox.ScopeEnvVar)))
			return nil
		},
	}
}

// newTimerCmd builds the `timer` category parent over `create`, `list` and `delete`. Its Args+RunE
// pair is load-bearing as newEnvCmd's is: bare `kc timer` renders the help and exits 0, a typo'd
// `kc timer <unknown>` is the resolved-command rejection, exit 2.
func newTimerCmd() *cobra.Command {
	timer := &cobra.Command{
		Use:   "timer",
		Short: "This project's timers — scheduled prompts (create / list / delete)",
		Long: "timer manages the timers of this environment's own project: prompts the controller runs on a " +
			"schedule, once at a set time or on a cron schedule, in an environment of the project. `create` adds " +
			"one, `list` shows each with its next run and its last success and failure, `delete` removes one. " +
			"Every verb acts on this project alone and names no repository; a timer of another project is not " +
			"found.",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			return cmd.Help()
		},
	}
	timer.AddCommand(newTimerCreateCmd(), newTimerListCmd(), newTimerDeleteCmd())
	return timer
}

// newTimerCreateCmd builds `kc timer create`. The prompt comes from --prompt-file (stdin under `-`),
// never a positional — a multi-line prompt is the wrong shape for a shell word — so NoArgs makes a
// stray token a usage error. The flag rules cobra enforces before RunE, each exit 2: --title and
// --prompt-file required, exactly one of --at and --cron. Everything else about a timer is the
// controller's to refuse.
func newTimerCreateCmd() *cobra.Command {
	var a timercli.CreateArgs
	cmd := &cobra.Command{
		Use:   "create --title <title> (--at <time> | --cron <expr>) --prompt-file <path|->",
		Short: "Create a timer for this project; prints it",
		Long: "create adds a timer to this environment's own project: the prompt, read from --prompt-file (or " +
			"from stdin with `--prompt-file -`), runs once at --at, an RFC 3339 time with an offset, or on the " +
			"five-field --cron schedule, read in the deployment's timezone. --model and --reasoning-effort choose " +
			"the run's; absent, the engine's default applies. The controller validates the timer and refuses an " +
			"invalid one with its reason.",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(timerCreate(timerDeps(), a))
			return nil
		},
	}
	f := cmd.Flags()
	f.StringVar(&a.Title, "title", "", "the timer's title")
	f.StringVar(&a.At, "at", "", "run once, at this RFC 3339 time with an offset (e.g. 2026-09-20T09:00:00+02:00)")
	f.StringVar(&a.Cron, "cron", "", "run on this five-field cron schedule (minute hour day-of-month month day-of-week)")
	f.StringVar(&a.PromptFile, "prompt-file", "", "read the prompt from this file, or from stdin with -")
	f.StringVar(&a.Model, "model", "", "the model the run uses (default: the engine's)")
	f.StringVar(&a.ReasoningEffort, "reasoning-effort", "", "the reasoning effort the run uses (default: the engine's)")
	_ = cmd.MarkFlagRequired("title")
	_ = cmd.MarkFlagRequired("prompt-file")
	cmd.MarkFlagsOneRequired("at", "cron")
	cmd.MarkFlagsMutuallyExclusive("at", "cron")
	return cmd
}

// newTimerListCmd builds `kc timer list`: a table of the project's timers, or under --output=json each
// timer whole as the controller answered it. An unrecognised --output value is its own exit-2
// rejection via checkOutputValue.
func newTimerListCmd() *cobra.Command {
	var output string
	cmd := &cobra.Command{
		Use:   "list",
		Short: "List this project's timers (id, schedule, next run, last success, last failure, title); --output=json emits each whole",
		Long: "list shows this environment's own project's timers: each one's id (what `kc timer delete` takes), " +
			"its schedule, its next run, its last successful run and its last skipped or failed run with the " +
			"reason, and its title. A one-off whose scheduled run failed or was skipped shows " +
			"`retry <n> at <time>` as its next run while a retry is pending, and `in error` once its retries " +
			"are used up. Times read in the timer's own timezone, with their offset. --output=json emits " +
			"every timer whole, prompt included.",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			if !checkOutputValue(cmd, output) {
				return nil
			}
			exit(timerList(timerDeps(), output == outputJSON))
			return nil
		},
	}
	cmd.Flags().StringVar(&output, "output", "", outputFlagUsage)
	_ = cmd.RegisterFlagCompletionFunc("output", outputValueCompletion)
	return cmd
}

// newTimerDeleteCmd builds `kc timer delete <timer-id>`; ExactArgs(1) makes the wrong positional count
// a usage error.
func newTimerDeleteCmd() *cobra.Command {
	return &cobra.Command{
		Use:   "delete <timer-id>",
		Short: "Delete one of this project's timers by id",
		Long: "delete removes one of this environment's own project's timers, by the id `kc timer list` shows; " +
			"none of its later occurrences runs. An id that names no timer of this project is not found.",
		Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(timerDelete(timerDeps(), args[0]))
			return nil
		},
	}
}

// newProjectCmd builds the `project` category parent: the pure-local build/test/lint/setup runner
// over `.kubecoder/project.yaml` (slice 074, D148). The four execution verbs plus the two
// introspection verbs (`list`/`info`) are registered here. It carries the same Args+RunE pair as
// `env`, for the same cobra reason: bare `kc project` renders the project help and exits 0, while a
// typo'd `kc project <unknown>` is a usage rejection (exit 2) rather than a silent success.
func newProjectCmd() *cobra.Command {
	project := &cobra.Command{
		Use:   "project",
		Short: "Run a repo's curated build/test/lint/setup automation (reads .kubecoder/project.yaml)",
		Long: "project runs the curated automation declared in .kubecoder/project.yaml. The execution " +
			"verbs (setup/build/test/lint) run each selected component's statements in file order " +
			"with terse init.d-style output: setup and build stop at the first failing statement, " +
			"test and lint run every statement and exit non-zero if any failed; build, test and lint " +
			"exit 3 when no statement ran in the requested scope. A passing statement prints the last " +
			"lines of its output under its status line (--tail), and every run streams its full output " +
			"into a log file under " + projectcli.DefaultLogDir + ", which the run names in its first " +
			"line and again in its last; each status line names its statement before the statement " +
			"runs, so a killed run still shows both. The directory keeps the newest 20 runs. test warns, in one line, about a component whose " +
			"pyproject.toml, poetry.lock or uv.lock changed since its last passing setup, and runs its " +
			"statements regardless. `list` and `info` " +
			"introspect the manifest without running anything. It is pure-local: it reads the file " +
			"and runs subprocesses, with no worker daemon, controller, or Kubernetes contact.",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			return cmd.Help()
		},
	}
	project.AddCommand(
		newProjectVerbCmd(projectcli.VerbSetup, "Run each selected component's setup statements"),
		newProjectVerbCmd(projectcli.VerbBuild, "Run each selected component's build statements"),
		newProjectVerbCmd(projectcli.VerbTest, "Run each selected component's test statements"),
		newProjectVerbCmd(projectcli.VerbLint, "Run each selected component's lint statements"),
		newProjectListCmd(),
		newProjectInfoCmd(),
	)
	return project
}

// newProjectListCmd builds `kc project list`: the component-keyed introspection primitive (name /
// cwd / description in file order). `--output=json` swaps the human columns for a machine-readable
// JSON array (mirroring `kc session status --output=json`); the flag absent ⇒ human columns; an
// unrecognised value is its own exit-2 rejection via checkOutputValue. It is
// whole-repo introspection, so it takes NO `--project` and NO `-v/--verbose` — `Args: cobra.NoArgs`
// makes a stray positional AND an unknown flag (`kc project list --project x`) a cobra usage error
// that PRINTS its error line plus the usage block (exit 2). It owns its exit code via the `exit` seam,
// mirroring the execution verbs (an absent manifest is a loud non-zero error, WK-14).
func newProjectListCmd() *cobra.Command {
	var output string
	cmd := &cobra.Command{
		Use:   "list",
		Short: "List the repo's components (name, cwd, description) from .kubecoder/project.yaml; --output=json emits a JSON array",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			if !checkOutputValue(cmd, output) {
				return nil
			}
			exit(projectList(projectDeps(), output == outputJSON))
			return nil
		},
	}
	cmd.Flags().StringVar(&output, "output", "", outputFlagUsage)
	_ = cmd.RegisterFlagCompletionFunc("output", outputValueCompletion)
	return cmd
}

// newProjectInfoCmd builds `kc project info`: the token-lean, verb-keyed capability map an in-pod
// agent reads to learn what automation a repo exposes. Like `list` it takes NO `--project` and NO
// `-v/--verbose` and uses `Args: cobra.NoArgs`. It owns its exit code via the `exit` seam; unlike
// every other verb an ABSENT manifest is a normal exit-0 "not set up" report (WK-10).
func newProjectInfoCmd() *cobra.Command {
	return &cobra.Command{
		Use:   "info",
		Short: "Print a token-lean, verb-keyed map of the repo's build/test automation",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			exit(projectInfo(projectDeps()))
			return nil
		},
	}
}

// newProjectVerbCmd builds one execution verb (setup/build/test/lint) — ALL FOUR are built from this
// one constructor, so anything set here lands on four registered commands at once. The `--project` and
// `-v/--verbose` flags are registered PER VERB (not persistent on the parent) so `kc project list
// --project x` is an unknown-flag usage error that prints its diagnostic (exit 2). `--project` is a
// StringSlice, giving WK-06's union of repeatable AND comma-list values for free. A positional
// argument names a component exactly as a `--project` value does, and the two join one selection, so
// cobra rejects no positional here: the runner owns the unknown-component and manifest-error exit
// codes via the `exit` seam. `--tail` sets Deps.Tail over the constructor's default.
//
// `--project`'s completion is registered here for the same reason — once in source, on all four
// commands. Its error is discarded because the flag it names is registered on the line above, so the
// lookup cannot fail.
func newProjectVerbCmd(verb, short string) *cobra.Command {
	var projects []string
	var verbose bool
	var tail int
	cmd := &cobra.Command{
		Use:               verb + " [component...]",
		Short:             short,
		Args:              cobra.ArbitraryArgs,
		ValidArgsFunction: projectComponentArgCompletion,
		RunE: func(cmd *cobra.Command, args []string) error {
			d := projectDeps()
			d.Tail = tail
			exit(projectRun(d, verb, append(args, projects...), verbose))
			return nil
		},
	}
	cmd.Flags().StringSliceVar(&projects, "project", nil, "component(s) to run (repeatable and/or comma-separated); default all")
	_ = cmd.RegisterFlagCompletionFunc("project", projectComponentCompletion)
	cmd.Flags().BoolVarP(&verbose, "verbose", "v", false, "stream raw output for every command (debugging aid; discouraged)")
	cmd.Flags().IntVar(&tail, "tail", projectcli.DefaultTail, "lines of a passing command's output to print under its status line; 0 prints none")
	return cmd
}
