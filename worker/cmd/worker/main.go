// Command worker is the single static Go binary that selects its mode from its argv[0] basename
// (D125): invoked as `worker` it runs the env server (the daemon); invoked as `cexecd` it runs the
// tool-sidecar exec daemon, serving the exec socket named by its single argument; invoked as
// `kanikod` it runs the image builder's daemon, serving that same socket in the mode where every
// request is a build; invoked as `cexec` it is the cexec short-circuit; invoked as `kaniko` it is the
// image builder's client, streaming a build context to that daemon; invoked as `sandboxinit` it is
// the write-scope box's init, which a daemon starts to run a command boxed; invoked as
// `renderpolicy` it renders the managed policy once, as an init container's command, and exits;
// invoked under any other name (canonically `kc`) it is the user-facing connect/exec CLI. dispatch
// (below) owns that selection.
//
// As the daemon, the worker loads the per-env input, kicks off setup in the background, serves the
// control API on the private control port (surface ③) plus the unauthenticated localhost sub-path
// (127.0.0.1:44556) plus the loopback MCP server, and holds the pod open until SIGTERM/SIGINT. The
// localhost sub-path exposes the launch-cwd candidate list (the folders carrying a tracked
// CLAUDE.md across the configured repo dirs plus every other git repo one level under the work
// root) from a HEAD-keyed discoverer (D104). The `worker` invocation name is
// the ONLY one that serves — it does not parse subcommands and it never prints help.
//
// The `kc` commands are short-lived foreground CLIs that exit their own code: the `session`
// category (`kc session` connects — reusing a session in the calling folder through the two-tab
// picker or creating one, with `--new` forcing the create and `--ui` forcing the picker —
// `attach <name>` non-interactively attaches the exactly-named live tmux
// session the VS Code session-restore extension's terminals reopen, never creating it); the `env`
// category (`env restart` applies this pod's own env config by recreating it, `env stop` stops it,
// `env rename` changes its display name); and `cexec
// <container> <cmd…>`, which execs into a sibling container in the same pod (the cexec package) and
// exits the remote code. cexec is ALSO reached via the slice-017 `cexec` symlink (when
// basename(argv[0]) is `cexec`), with the container as the first arg after argv[0] — a pre-cobra
// short-circuit (isCexecSymlink). Bare `kc` prints help and exits 0; it never serves. The
// worker itself writes no tasks file.
//
// slog is the DAEMON's channel (D155): dispatch installs a text handler at Info on stderr for the
// three daemon names (`worker`, `cexecd` and `kanikod`) and a fully silent handler for every other
// arm, so the `kc` CLI (cobra tree and the `cexec`/`kaniko` symlinks alike) emits no log records and
// speaks to the user on stdout/stderr only.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/capability"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/confighash"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/cwds"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/drive"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/envname"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/envuse"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/headless"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/mcp"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/notify"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/opensession"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/projects"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setup"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setupstate"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/vscodeext"
)

// shutdownTimeout bounds the graceful http.Server.Shutdown; the kubelet default 30s grace is
// ample for the sub-second registry persist plus draining in-flight requests.
const shutdownTimeout = 10 * time.Second

func main() {
	dispatch(os.Args)
}

// dispatch selects the worker's mode from argv[0]'s basename (D125) and routes through the shared
// `exit`/`runServe`/`cexecRun` seams, so all three modes are unit-testable without a real bind. It
// is extracted from main() (which passes os.Args) so tests can drive it with explicit argv.
//
// It is ALSO the one place the mode's LOGGING CHANNEL is selected (D155): slog is the daemon's
// channel; the `kc` CLI — the cobra tree AND the cexec symlink short-circuit — emits no slog at all
// and prints to stdout/stderr only. The channel is installed here, before any arm runs, so the
// daemon's earliest run() lines still land while no CLI path can leak a log record (the shared
// internal/exec OSRunner logs every command it runs; under `kc project setup` those lines used to
// interleave with the terse status output).
func dispatch(argv []string) {
	daemon := isDaemonInvocation(argv)
	execDaemon := isExecDaemonInvocation(argv)
	buildDaemon := isBuildDaemonInvocation(argv)
	slog.SetDefault(slog.New(modeHandler(daemon || execDaemon || buildDaemon, os.Stderr)))

	// cexec symlink short-circuit (D079): checked BEFORE the basename switch and cobra, because the
	// symlink argv carries the container as the first arg after argv[0] with no command token, so
	// cobra would misresolve it. The post-argv[0] args (argv[1:]) flow verbatim to cexec.Run. It is a
	// CLI arm, so it runs on the silent channel — `cexec` must not log differently depending on
	// whether it was reached through the symlink or as `kc cexec …`.
	if len(argv) > 0 && isCexecSymlink(argv[0]) {
		exit(cexecRun(cexecDeps(), argv[1:]))
		return
	}

	// The `kaniko` symlink is the image builder's client, checked here for the same reason as cexec:
	// its argv carries executor flags with no command token, so cobra would misresolve them and an
	// unrecognised basename would otherwise fall into the `kc` tree. A CLI arm, so it runs on the
	// silent channel — the builder's own logging is the daemon's, in the builder container.
	if len(argv) > 0 && isKanikoSymlink(argv[0]) {
		exit(kanikoRun(kanikoDeps(), argv[1:]))
		return
	}

	// The write-scope box's init (internal/sandbox): started by a daemon in a fresh user and mount
	// namespace, it lays the box's mounts and execs the boxed command in its own process, so it
	// returns only when that command never ran. Not a daemon, so it runs on the silent channel and
	// reports a failure on the status descriptor its argv names, or on stderr.
	if isSandboxInitInvocation(argv) {
		exit(runSandboxInit(argv[1:], os.Stderr))
		return
	}

	// The managed policy render (setup.RunPolicyRender): an init container's command, run once per
	// pod start before the dev container exists. It exits 0 whatever the render did — a failed render
	// is recorded in the policy directory for the daemon's render-claude-md step, and a non-zero exit
	// here would have the kubelet restart the init container and hold the pod in its init phase. Not
	// a daemon, so it runs on the silent channel and says what it did on stderr.
	if isPolicyRenderInvocation(argv) {
		runPolicyRender(os.Stderr)
		exit(0)
		return
	}

	// The `worker` invocation name is the ONLY one that serves. It does not build cobra, parse
	// subcommands, or print help; trailing args are ignored. A run() error maps to exit 1 EXPLICITLY
	// (these lines moved verbatim off the deleted `serve` RunE), so the serve→1 contract can never
	// collapse into cobra's usage→2 path.
	if daemon {
		if err := runServe(); err != nil {
			slog.Error("worker failed", "error", err)
			exit(1)
			return
		}
		exit(0)
		return
	}

	// The `cexecd` invocation name is the tool-sidecar exec daemon (slice 125): it binds the exec
	// socket named by its single argument and serves it until SIGTERM, which is what holds the tool
	// container open. Like the `worker` arm it builds no cobra tree and maps a failure to exit 1
	// EXPLICITLY, so a daemon failure can never collapse into cobra's usage→2 path.
	if execDaemon {
		if err := runExecDaemon(argv[1:]); err != nil {
			slog.Error("exec daemon failed", "error", err)
			exit(1)
			return
		}
		exit(0)
		return
	}

	// The `kanikod` invocation name is the image builder's daemon: the same exec socket the tool
	// sidecars serve, in the one mode where a request is not a command of the client's choosing but a
	// build. Like the other two daemon arms it builds no cobra tree and maps a failure to exit 1.
	if buildDaemon {
		if err := runBuildDaemon(argv[1:]); err != nil {
			slog.Error("build daemon failed", "error", err)
			exit(1)
			return
		}
		exit(0)
		return
	}

	// Any other basename (canonically `kc`) → the connect/exec cobra tree. Every ACTION command
	// os.Exits its own code from inside RunE (via the exit seam), so control returns here for ONLY
	// two cobra-handled paths:
	//   - a non-nil error → a cobra usage/resolution error (unknown command, bad flag, an Args
	//     validator failure). NO command in the tree silences cobra (newRootCmd sets no Silence* flag
	//     anywhere), so the rejection is NEVER silent: cobra has already printed its own diagnostic —
	//     the error line plus the usage block on a resolved command, or the error line plus a
	//     `Run 'kc --help' for usage.` pointer for a root-level unknown command → exit 2.
	//   - a nil error → cobra rendered help (bare `kc`, the `help` command, any `--help`/`-h`, or a
	//     memberless category parent) → exit 0.
	// dispatch deliberately sets NO out/err writer on the root, so BOTH halves of that diagnostic land
	// on os.Stderr (cobra's usage block writes through the root's OUT writer, which falls back to
	// stderr) while help keeps rendering to stdout. The command-specific 3/125/255/remote codes are
	// surfaced from RunE before control ever reaches here, so they can never collapse into this
	// generic usage path.
	//
	// The command line comes from the argv dispatch was HANDED, pushed in explicitly: cobra resolves
	// it from the process-global os.Args[1:] whenever it is given none, which would make this arm
	// ignore its own parameter. The slice is always set and never nil — a nil IS cobra's fall-back
	// signal — so an empty argv (only reachable from a test) resolves to an empty command line rather
	// than to whatever the test binary was invoked with.
	cmdline := []string{}
	if len(argv) > 0 {
		cmdline = argv[1:]
	}
	root := newRootCmd()
	root.SetArgs(cmdline)
	if err := root.Execute(); err != nil {
		exit(2)
		return
	}
	exit(0)
}

// isDaemonInvocation reports whether argv selects the daemon: basename(argv[0]) is EXACTLY `worker`
// — an exact ==, never a prefix, so an unknown basename can never fall through to the daemon
// (footgun-safe reading of D125). An empty argv (only reachable from a test) cannot index argv[0];
// it is not the daemon and falls through to the CLI arm (which never serves) rather than panicking.
// filepath.Base("") is "." for a present-but-empty argv[0].
func isDaemonInvocation(argv []string) bool {
	if len(argv) == 0 {
		return false
	}
	return filepath.Base(argv[0]) == "worker"
}

// modeHandler returns the logging channel for the selected mode (D155): a daemon logs — a text
// handler at Info, on w (os.Stderr in production, unchanged in level, destination, and format) — and
// every other mode gets the silent channel. ALL THREE daemons take the live channel: the env daemon,
// the `cexecd` exec daemon and the `kanikod` build daemon are servers, while `cexec` and `kc` keep
// the dead handler. w is a parameter so a test can assert what each channel actually writes to its
// sink.
func modeHandler(daemon bool, w io.Writer) slog.Handler {
	if daemon {
		return slog.NewTextHandler(w, &slog.HandlerOptions{Level: slog.LevelInfo})
	}
	return silentHandler{}
}

// silentHandler is the `kc` CLI's logging channel (D155): a DEAD slog sink, with no sink at all. It
// reports not-enabled at EVERY level — so `slog.Default().Enabled(ctx, …)` is false for
// Debug/Info/Warn/Error and a `slog.Info(…)` on any CLI-reachable path short-circuits before it
// formats a record — and it drops any record handed to it regardless, so it emits nothing at any
// level, ever. That is the enforcement of the rule, not a loophole: a CLI path with something to say
// PRINTS it (the cli packages already print through injected stdout/stderr writers); it never logs.
type silentHandler struct{}

func (silentHandler) Enabled(context.Context, slog.Level) bool  { return false }
func (silentHandler) Handle(context.Context, slog.Record) error { return nil }
func (h silentHandler) WithAttrs([]slog.Attr) slog.Handler      { return h }
func (h silentHandler) WithGroup(string) slog.Handler           { return h }

func run() error {
	cfg, err := config.Load(config.Environ())
	if err != nil {
		return err
	}

	// Establish the per-pod env-name file before serving (cosmetic, NON-fatal, every startup, not a
	// gating BuildSteps step): /run is per-pod and cleared on restart, so the file is (re)written
	// when a name is set and removed when unset, feeding the in-pod shell prompt.
	establishEnvName(cfg)

	// Record config.yaml's hash as this pod started it (every startup, NON-fatal, not a BuildSteps
	// step), so `kc env describe` can warn when the file has since changed.
	establishConfigHash(cfg)

	// Point the VS Code Remote server's Machine settings at the fleet-shared file (every startup,
	// every env pod, NON-fatal and not a gating BuildSteps step, like the env-name file above).
	establishMachineSettings(cfg)

	// Prune the env's VS Code server stores (every startup, NON-fatal, not a BuildSteps step). It runs
	// here, synchronously, because sshd, the web editor and the setup chain's retain-vscode-server step
	// all start below: no Remote-SSH client, editor or tunnel can run a server out of a store mid-prune.
	pruneVscodeStores(cfg)

	runner := wexec.OSRunner{}
	// The standalone in-memory session-report holder (slice 044): the SessionStart hook POSTs a
	// started-session report to the localhost surface and the manager folds it into the registry.
	// The registry is the sole durable occupant of the private state dir.
	reportHolder := session.NewReportHolder()
	sessions := session.NewManager(cfg, setup.NewLauncher(cfg, runner), reportHolder)
	// Prime the title memo from the derivations the registry's rows already carry, before anything
	// can pull /status: a title is a whole-file transcript parse, and without the seed every restored
	// session re-pays it on the first pull after this pod's restore.
	sessions.SeedTitleMemo()
	// The single cross-kind name authority (slice 075): the tmux Start path and the headless engine
	// both allocate names over its ONE union-under-one-lock, so a start and a create never collide and
	// a {name} op dispatches to whichever kind owns it. It is wired into BOTH the manager (Start) and
	// the engine (Create) — the same instance.
	nameAuthority := session.NewNameAuthority()
	sessions.SetNameAuthority(nameAuthority)
	// The headless session engine (the second session kind, D149): a claude subprocess driven over
	// stream-json stdin. Its on-disk condensed logs are process-lifetime, so sweep any orphaned logs
	// left by a prior pod on boot (best-effort — a failed sweep never gates startup).
	if err := headless.SweepLogs(); err != nil {
		slog.Warn("failed to sweep orphaned headless logs on boot", "error", err)
	}
	headlessEngine := headless.NewEngine(cfg, nameAuthority)
	hub := notify.New()
	// The shared, payload-less status-changed freshness closure (D126, completing D097): forwarded
	// on the SINGLE notification hub and injected into every /status producer, so every change to
	// the /status document pokes the controller to re-read it. It is DISTINCT from the open-session
	// hub — that stays a separate typed channel (WK-05).
	sig := statusSignal(hub, cfg.Env.EnvId)
	// The SECOND hub: the open-session push channel (D103), DISTINCT from the controller's
	// /notifications hub (WK-05). server.NewLocal's SSE route + open-existing route reach it via
	// rt.OpenSession; the manager Forwards a signal on create / open-existing via the field-injected
	// setter (NewManager's signature stays stable).
	openHub := opensession.New()
	sessions.SetOpenSignaler(openHub)
	sessions.SetStatusSignal(sig)
	// The headless engine is the second session-set producer: it pokes on its own create / end / reap
	// and on every resolved turn, so a headless session moves the controller on the same terms an
	// interactive one does.
	headlessEngine.SetStatusSignal(sig)
	// The launch-cwd discoverer (D104): scans the configured repo dirs, then the other git repos one
	// level under the work root, for tracked-CLAUDE.md candidates over the same git runner, caching
	// per folder by HEAD; served by the localhost GET /local/sessions/cwds.
	cwdLister := cwds.New(cfg, runner)
	// Hoist the tunnel into a local so its status-changed setter can be wired: the runtime.CodeTunnel
	// interface deliberately does not expose SetStatusSignal (a production-only seam, like the
	// manager's), so the concrete *capability.CodeTunnel is needed here to inject the shared closure.
	tunnel := capability.NewCodeTunnel(cfg)
	tunnel.SetStatusSignal(sig)
	rt := runtime.New(cfg, tunnel, sessions, hub, openHub, cwdLister)
	// The sshd capability (slice 170): an unprivileged OpenSSH daemon in the dev container, supervised
	// for the pod's life. Hoisted into a local for the tunnel's reason — the runtime.Sshd interface
	// deliberately exposes neither SetStatusSignal nor the supervisor — and injected as a public field
	// like Drive and Projects.
	sshd := capability.NewSshd(cfg)
	sshd.SetStatusSignal(sig)
	rt.Sshd = sshd
	// The web editor: `code serve-web` on a Unix socket, published on the pod's address behind its
	// token gate and supervised with it for the pod's life in every environment. Hoisted into a local
	// for sshd's reason.
	editor := capability.NewEditor(cfg)
	editor.SetStatusSignal(sig)
	rt.Editor = editor
	// The HTTPS of the ports that ask for it, where the deployment has no HTTPS proxy. Hoisted into a
	// local for sshd's reason.
	https := capability.NewHttps(cfg)
	https.SetStatusSignal(sig)
	rt.Https = https
	// The localhost turn-boundary route fires the same closure for the interactive kind, whose turn
	// boundaries originate in Claude itself and reach the worker as a hook POST.
	rt.StatusSignal = sig
	// The cross-kind drive coordinator (slice 075): the ONE seam both the surface-③ mux and the
	// localhost sub-path reach for the headless ops + the unified status/end/list. It composes the
	// tmux manager + the headless engine + the shared name authority (which runtime.New does not
	// receive), so it is injected as a public field after construction (like SetupState).
	rt.Drive = drive.New(sessions, headlessEngine, nameAuthority)
	// The env-wide project-command coordinator (slice 076): fans the single-repo `kc project` runner
	// out over the config's repo dirs for the surface-③ POST /projects/{verb} route.
	// A public field like Drive (it composes projectcli seams runtime.New does not receive).
	rt.Projects = projects.New(cfg)
	// The VS Code viewer-presence claim table (slice 108): which tmux client PIDs the connected
	// windows report they are showing, fed by the localhost POST /local/viewers route. A public field
	// like Drive and Projects. Until reports arrive it stays empty, so nothing is ever adopted. It is
	// hoisted into a local because the phantom-attach reaper below reads the SAME instance the route
	// claims through.
	viewers := session.NewViewerPresence()
	rt.Viewers = viewers
	// The environment's use (/status `activity`): a connected window, an open SSH session, or a turn in
	// flight in either session kind — the in-memory engine first. It samples on its own tick and pokes
	// the shared closure only when the verdict flips; sshd's authentications reach it directly, so a
	// session shorter than a tick still counts.
	use := envuse.New(viewers, sshd, headlessEngine, sessions)
	use.SetStatusSignal(sig)
	sshd.SetLoginSignal(use.Login)
	rt.EnvUse = use
	// The setup-status holder is created inside runtime.New; wire its status-changed fire so every
	// advisory publish pokes the controller (the fire now lives in the holder, not in RunAdvisorySetup).
	rt.SetupStatus.SetSignal(sig)

	steps := setup.BuildSteps(rt, runner)
	names := make([]string, len(steps))
	for i, s := range steps {
		names[i] = s.Name
	}
	rt.SetupState = setupstate.New(names)
	// The gating state machine is the fourth /status producer (D126) — it owns the phase field. Its
	// wiring cannot sit with the three above: runtime.New leaves SetupState nil (the step list is only
	// known here), and it must be wired before RunSetup is launched below or the first transitions poke
	// nothing.
	rt.SetupState.SetStatusSignal(sig)

	// Background goroutines share one context cancelled on shutdown so they stop cleanly.
	bgCtx, stopBG := context.WithCancel(context.Background())
	defer stopBG()

	// Setup shells out to git/tmux/the VS Code CLI; run it off the request path so the API
	// (and the /readyz progress it reports) stays responsive while bring-up proceeds. The
	// launch-claude step restores the whole registry.
	go setupstate.RunSetup(steps, rt.SetupState)

	// The advisory setup sequence — apt, the project-setup walk, the `setup:` commands — runs in its
	// own background goroutine, decoupled from readiness (slice 005): the env reaches Ready
	// independent of it, and a setup failure is recorded in the status block but never gates
	// /readyz. It honours bgCtx for shutdown. Its project walk and `setup:` lines wait for the gating
	// chain's github-auth step to settle, so they run after the git credential is written; the gating
	// chain never waits on it.
	go setup.RunAdvisorySetup(bgCtx, cfg, runner, rt.SetupStatus, rt.SetupState.Settled(setup.StepGithubAuth), os.Stdout)

	// The monitor reaps sessions that have ended (remove if still running, keep if was-running).
	go sessions.RunMonitor(bgCtx)

	// The sshd supervisor: it waits for the controller's host-identity push (or the identity a
	// container restart left on the volume), then keeps the daemon running, restarting it with
	// backoff. It is deliberately NOT a setup step — an env whose sshd is down still reaches Ready.
	go sshd.Run(bgCtx)

	// The editor's supervisor starts here, after the store prune above, so no release is pruned from
	// under it; like sshd's it is no setup step — an env is Ready whether or not its editor answers.
	go editor.Run(bgCtx)

	// The HTTPS ports wait for the controller's certificate and serve for the pod's life. They are no
	// setup step either — an env is Ready whether or not it has a certificate.
	go https.Run(bgCtx)

	// The extension installer (slice 170): a Remote-SSH client downloads its OWN VS Code server under
	// ~/.vscode-server, and the editor its release into the CLI data dir's serve-web/, so the worker
	// waits for one to appear, installs the shipped vsix through it, and stops — one attempt per pod.
	// Like the supervisors above it is no setup step — an env is Ready whether or not a window ever
	// connects.
	go vscodeext.NewInstaller(cfg, runner).Run(bgCtx)

	// The headless idle reaper tears down a headless session idle for ≥1h (process + list entry +
	// on-disk log + name release); it honours bgCtx for shutdown.
	go headlessEngine.RunReaper(bgCtx)

	// The phantom-attach reaper detaches the tmux clients whose VS Code window has gone away (slice
	// 108), so a disconnected session stops reporting itself connected. It reaps only ptyHost-parented
	// clients some window once claimed, so it stays inert until viewer reports arrive.
	go session.NewReaper(viewers).Run(bgCtx)

	// The use monitor samples the environment's use for the pod's life.
	go use.Run(bgCtx)

	// Surface ③ on the pod IP (token-protected) + the unauthenticated localhost sub-path on a
	// SECOND listener bound to 127.0.0.1:44556 only (the bind is the security boundary, BND-02) +
	// the Claude-facing MCP server on a THIRD listener bound to 127.0.0.1:44557 only (loopback is
	// the security boundary, slice 004/D074).
	mcpHandler, err := mcp.NewHandler(rt)
	if err != nil {
		return err
	}
	srv := &http.Server{Addr: fmt.Sprintf("0.0.0.0:%d", cfg.ControlPort), Handler: server.New(rt)}
	localSrv := &http.Server{Addr: localclient.LocalAddr, Handler: server.NewLocal(rt)}
	mcpSrv, stopMCPStreams := newMCPServer(mcpHandler)
	defer stopMCPStreams()

	slog.Info("worker serving", "env", cfg.Env.EnvId, "port", cfg.ControlPort)
	slog.Info("localhost serving", "addr", localclient.LocalAddr)
	slog.Info("mcp serving", "addr", mcp.MCPAddr, "path", mcp.MCPPath)
	// drain ends every long-lived stream BEFORE the graceful Shutdowns — http.Server.Shutdown does
	// not cancel in-flight request contexts, so without this each Shutdown would burn the full
	// timeout waiting on a parked handler. The two SSE handlers (/notifications,
	// /local/sessions/events) end on their hubs' broadcast; the MCP listener's standing GET ends on
	// its own base context (newMCPServer).
	drain := func() {
		hub.Shutdown()
		openHub.Shutdown()
		stopMCPStreams()
	}
	return serveLoop(srv, localSrv, mcpSrv, stopBG, sessions.FlipRunningToWasRunning, drain)
}

// establishEnvName (re)establishes the per-pod /run/kubecoder/env-name file from cfg.EnvName via
// the shared envname helper, reading the cfg.EnvNamePath FIELD (defaulted from envname.DefaultPath,
// overridable by tests). A non-empty name writes the file; an empty name removes it. Any
// mkdir/write/remove failure is NON-fatal — it is logged and swallowed, never returned, so the
// cosmetic file can never brick startup (D-A1). Extracted from run() so the non-fatal contract is
// unit-testable against a t.TempDir() path.
func establishEnvName(cfg *config.Config) {
	var err error
	if cfg.EnvName != "" {
		err = envname.Write(cfg.EnvNamePath, cfg.EnvName)
	} else {
		err = envname.Remove(cfg.EnvNamePath)
	}
	if err != nil {
		slog.Warn("failed to establish env-name file", "error", err)
	}
}

// establishConfigHash records the primary checkout's config.yaml hash at cfg.ConfigHashPath unless
// a record already exists (confighash.Establish). A failure is NON-fatal: it is logged and swallowed,
// and the only cost is a describe that cannot warn.
func establishConfigHash(cfg *config.Config) {
	if err := confighash.Establish(confighash.ConfigPath(cfg.LaunchCwd()), cfg.ConfigHashPath); err != nil {
		slog.Warn("failed to record the config.yaml hash", "error", err)
	}
}

// establishMachineSettings points the VS Code Remote server's per-pod Machine settings file at the
// fleet-shared file (setup.LinkSharedMachineSettings). ~/.vscode-server is the Remote server's own
// per-env overlay and has nothing to do with the code-tunnel capability, so the establish runs in
// EVERY env pod and is never gated on cfg.TunnelEnabled(). A failure is NON-fatal — logged and
// swallowed, never returned — so the link can never brick startup. Extracted from run() so both
// contracts are unit-testable: setup.LinkSharedMachineSettings reads no capability, so a tunnel
// gate could only be written here or at run()'s call site, and machinesettings_test.go turns red on
// the former (run() itself has no test harness, like every other establish it calls).
func establishMachineSettings(cfg *config.Config) {
	if err := setup.LinkSharedMachineSettings(cfg); err != nil {
		slog.Warn("failed to link the shared VS Code Machine settings", "error", err)
	}
}

// pruneVscodeStores prunes the VS Code server stores (vscodeext.PruneStores). A failure is NON-fatal —
// logged and swallowed, never returned — so the prune can never brick startup.
func pruneVscodeStores(cfg *config.Config) {
	if err := vscodeext.PruneStores(cfg); err != nil {
		slog.Warn("failed to prune the VS Code server stores", "error", err)
	}
}

// newMCPServer builds the loopback MCP listener on a cancellable base context and returns the
// cancel that ends every request context on it. The go-sdk's Streamable HTTP handler parks a
// client's standing GET until THAT request context is cancelled (its hangResponse returns on
// ctx-cancel, stream completion or session close alone), none of which http.Server.Shutdown does —
// so without this cancel the MCP Shutdown burns its whole deadline whenever Claude holds the GET
// open. The cancellation is scoped to this listener: the other two end their streams through their
// SSE hubs, and a base context shared with them would also cancel in-flight NON-streaming requests,
// which is what their graceful Shutdown exists to let finish.
func newMCPServer(h http.Handler) (*http.Server, context.CancelFunc) {
	ctx, cancel := context.WithCancel(context.Background())
	return &http.Server{
		Addr:        mcp.MCPAddr,
		Handler:     h,
		BaseContext: func(net.Listener) context.Context { return ctx },
	}, cancel
}

// httpServer is the slice of *http.Server serveLoop drives — extracted so the two-server start
// + graceful-shutdown join + the localhost listener-failure propagation are unit-testable
// without a real bind (TS-09).
type httpServer interface {
	ListenAndServe() error
	Shutdown(ctx context.Context) error
}

// serveLoop starts the three listeners (each on its OWN serveErr channel), then watches a
// SIGTERM/SIGINT signal and ALL three serve channels. A non-ErrServerClosed error from ANY
// listener is fatal — it is returned (the process exits non-zero), symmetric across all three,
// so a 127.0.0.1:44556 (localhost) or 127.0.0.1:44557 (MCP) bind/serve failure is OBSERVED at
// startup rather than silently swallowed until SIGTERM (REQ-28 / slice 004 BND-01). On SIGTERM
// the registry is flipped+persisted, then drain() ends the long-lived streams on all three listeners
// so their handlers return promptly, then EACH of the three servers is Shutdown with its OWN
// context.WithTimeout(shutdownTimeout) deadline, then it returns cleanly. A fatal-listener path
// returns BEFORE any of this, so neither the flip nor the drain runs there.
func serveLoop(srv, localSrv, mcpSrv httpServer, stopBG func(), flip func() error, drain func()) error {
	serveErr := make(chan error, 1)
	go func() { serveErr <- srv.ListenAndServe() }()

	serveErr2 := make(chan error, 1)
	go func() { serveErr2 <- localSrv.ListenAndServe() }()

	serveErr3 := make(chan error, 1)
	go func() { serveErr3 <- mcpSrv.ListenAndServe() }()

	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)

	select {
	case err := <-serveErr:
		return fatalServeErr(err)
	case err := <-serveErr2:
		// The localhost surface is NOT optional: a bind/serve failure here is fatal, symmetric
		// with serveErr — not swallowed until the next SIGTERM.
		return fatalServeErr(err)
	case err := <-serveErr3:
		// The MCP server is NOT optional either: a bind/serve failure here is fatal, symmetric
		// with the other two listeners.
		return fatalServeErr(err)
	case <-sig:
	}

	// Graceful shutdown ordering (M2): stop the monitor FIRST so no monitor tick overlaps the
	// flip, then flip running->was-running + persist BEFORE teardown, then drain the SSE handlers,
	// then shut ALL three servers down gracefully, then return cleanly.
	stopBG()
	// A failed persist is logged by the session manager's sole registry writer (registry path + error
	// + the shutdown framing), so it is NOT logged again here; shutdown continues best-effort.
	_ = flip()

	// End the long-lived streams BEFORE the graceful Shutdowns — otherwise a Shutdown would block on
	// a parked handler for the full deadline. Each server then gets its OWN fresh deadline (WK-02):
	// the localhost and MCP listeners no longer inherit an already-expired context from the control
	// listener's Shutdown.
	drain()
	gracefulShutdown(srv, "graceful shutdown error")
	gracefulShutdown(localSrv, "localhost graceful shutdown error")
	gracefulShutdown(mcpSrv, "mcp graceful shutdown error")
	return nil
}

// gracefulShutdown shuts one listener down with its OWN context.WithTimeout(shutdownTimeout) so the
// three listeners never share a single (possibly already-expired) deadline (WK-02). A Shutdown error
// is logged under label and teardown continues.
func gracefulShutdown(s httpServer, label string) {
	ctx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer cancel()
	if err := s.Shutdown(ctx); err != nil {
		slog.Error(label, "error", err)
	}
}

// fatalServeErr maps a ListenAndServe result to run()'s return: a clean ErrServerClosed (from a
// Shutdown) is not an error; any other non-nil error is fatal.
func fatalServeErr(err error) error {
	if err != nil && !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return nil
}
