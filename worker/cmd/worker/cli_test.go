package main

import (
	"bytes"
	"log"
	"log/slog"
	"os"
	"strings"
	"testing"

	"github.com/spf13/cobra"

	"github.com/pvginkel/KubeCoder/worker/internal/cexec"
	"github.com/pvginkel/KubeCoder/worker/internal/manual"
	"github.com/pvginkel/KubeCoder/worker/internal/projectcli"
	"github.com/pvginkel/KubeCoder/worker/internal/renamecli"
	"github.com/pvginkel/KubeCoder/worker/internal/sessioncli"
	"github.com/pvginkel/KubeCoder/worker/internal/synccli"
)

// runCLI drives a freshly-built root command with the given args, capturing stdout/stderr and the
// exit code routed through the package-level `exit` seam. It restores the real seams after the run
// so tests stay independent. The mechanism mirrors main(): action commands exit() their own code
// from RunE; cobra's resolution/help paths return through Execute() and main maps them (nil→0,
// err→2). Because exit is overridden to RECORD (not terminate), a RunE that calls exit() then
// `return nil` records the action's code AND lets Execute() return nil — so the recorded code is
// the authoritative one and we only fall back to the Execute()-mapped code when no action exited.
func runCLI(t *testing.T, args []string) (code int, stdout, stderr string) {
	t.Helper()

	origExit := exit
	t.Cleanup(func() { exit = origExit })

	exited := false
	exit = func(c int) { exited = true; code = c }

	var out, errb bytes.Buffer
	root := newRootCmd()
	root.SetOut(&out)
	root.SetErr(&errb)
	root.SetArgs(args)

	err := root.Execute()
	if !exited {
		// No action command exited — a cobra-handled path. Map exactly as main() does.
		if err != nil {
			code = 2
		} else {
			code = 0
		}
	}
	return code, out.String(), errb.String()
}

// --- TS-02: cobra command tree (registration + resolution) under the `kc` root ---

// TS-02-01: the top-level command set is exactly session/env/cexec plus cobra's built-in help — and
// `serve` is NOT present (the daemon is reached only via the `worker` invocation name, not a cobra
// subcommand). No start-session/reconnect/attach top-level names exist either. cobra registers the
// built-in `help` command lazily at Execute() time, so the test materialises it explicitly to
// inspect the full top-level set.
func TestTopLevelCommandSet(t *testing.T) {
	root := newRootCmd()
	root.InitDefaultHelpCmd() // surface cobra's built-in `help` (added lazily during Execute).
	got := map[string]bool{}
	for _, c := range root.Commands() {
		got[c.Name()] = true
	}
	for _, want := range []string{"session", "env", "project", "cexec", "help"} {
		if !got[want] {
			t.Errorf("top-level command %q missing; have %v", want, names(root.Commands()))
		}
	}
	for _, gone := range []string{"serve", "start-session", "reconnect", "attach"} {
		if got[gone] {
			t.Errorf("top-level command %q must NOT exist (serve is retired; the daemon runs under the `worker` name)", gone)
		}
	}
	// our four commands plus cobra's built-in help; nothing else at the top level (no serve).
	if len(root.Commands()) != 5 {
		t.Errorf("top-level command count = %d (%v), want exactly 5 (session/env/project/cexec/help)",
			len(root.Commands()), names(root.Commands()))
	}
}

// TS-01-02: the session category lists create/reconnect/attach and carries no --create/--reconnect
// flags.
func TestSessionSubcommands(t *testing.T) {
	session := findCmd(t, newRootCmd(), "session")
	got := map[string]bool{}
	for _, c := range session.Commands() {
		got[c.Name()] = true
	}
	for _, want := range []string{"create", "reconnect", "attach"} {
		if !got[want] {
			t.Errorf("session subcommand %q missing; have %v", want, names(session.Commands()))
		}
	}
	for _, flag := range []string{"create", "reconnect"} {
		if session.Flags().Lookup(flag) != nil {
			t.Errorf("session must NOT carry a --%s flag (selection is by subcommand, not flag)", flag)
		}
	}
}

// TS-12-02: bare/create/reconnect carry --attach AND --no-attach; `session attach` carries NEITHER.
func TestSessionTransportFlagsPresence(t *testing.T) {
	session := findCmd(t, newRootCmd(), "session")
	for _, flag := range []string{"attach", "no-attach"} {
		if session.Flags().Lookup(flag) == nil {
			t.Errorf("bare session must carry the --%s flag", flag)
		}
	}
	for _, name := range []string{"create", "reconnect"} {
		sub := findCmd(t, session, name)
		for _, flag := range []string{"attach", "no-attach"} {
			if sub.Flags().Lookup(flag) == nil {
				t.Errorf("session %s must carry the --%s flag", name, flag)
			}
		}
	}
	// `session attach` carries NEITHER transport flag (WK-11 — it is unchanged).
	attach := findCmd(t, session, "attach")
	for _, flag := range []string{"attach", "no-attach"} {
		if attach.Flags().Lookup(flag) != nil {
			t.Errorf("session attach must NOT carry the --%s flag (unchanged, WK-11)", flag)
		}
	}
}

// TS-03-04 (was the memberless TS-01-03): env is now a non-memberless category that lists `sync`
// AND `rename` as members, still with a non-empty one-line summary, visible in root help.
func TestEnvCategoryHasSyncMember(t *testing.T) {
	env := findCmd(t, newRootCmd(), "env")
	got := map[string]bool{}
	for _, c := range env.Commands() {
		got[c.Name()] = true
	}
	for _, want := range []string{"sync", "rename"} {
		if !got[want] {
			t.Errorf("env subcommands = %v, want to include %q", names(env.Commands()), want)
		}
	}
	if strings.TrimSpace(env.Short) == "" {
		t.Error("env category must have a non-empty one-line summary")
	}
}

// TS-02-02: the root help lists every top-level command (session/env/cexec/help), names the tool
// `kc`, carries NO `serve` row, and has no stale `worker <verb>` CLI string.
func TestRootHelpListsAllCommands(t *testing.T) {
	code, stdout, _ := runCLI(t, []string{"--help"})
	if code != 0 {
		t.Fatalf("--help exit = %d, want 0", code)
	}
	for _, want := range []string{"session", "env", "cexec", "help"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("root help missing command %q; got:\n%s", want, stdout)
		}
	}
	// The help names the tool `kc` (the cobra Use), not `worker`.
	if !strings.Contains(stdout, "kc") {
		t.Errorf("root help does not name the tool `kc`; got:\n%s", stdout)
	}
	// `serve` is retired: it must not appear as a command row, and the daemon is reached only via the
	// `worker` invocation name. (cobra renders the Use as `kc [command]`, so the bare word `kc` is
	// present; we assert the absence of a `serve` command listing.)
	if strings.Contains(stdout, "serve") {
		t.Errorf("root help lists `serve` — it must be retired entirely; got:\n%s", stdout)
	}
	// the help renders each command's one-line summary, not just the bare names (falsifiable check
	// that the listing carries the category summaries).
	if !strings.Contains(stdout, "Connect to Claude sessions") {
		t.Errorf("root help does not render the session category summary; got:\n%s", stdout)
	}
	if !strings.Contains(stdout, "Per-env operations") {
		t.Errorf("root help does not render the env category summary; got:\n%s", stdout)
	}
}

// --- TS-02: exit-code conventions + help model (root) ---

// TS-02-03: bare `kc` (via the cobra tree) prints help to stdout, exits 0, and does NOT invoke serve
// — the footgun-guard. (dispatch([]string{"kc"}) is exercised end-to-end by TestDispatchModes.)
func TestBareKcPrintsHelpNoServe(t *testing.T) {
	origRun := runServe
	t.Cleanup(func() { runServe = origRun })
	served := false
	runServe = func() error { served = true; return nil }

	code, stdout, _ := runCLI(t, []string{})
	if code != 0 {
		t.Fatalf("bare kc exit = %d, want 0", code)
	}
	if served {
		t.Error("bare kc invoked serve — it must NEVER start the service")
	}
	if !strings.Contains(stdout, "Usage:") {
		t.Errorf("bare kc did not print help to stdout; got:\n%s", stdout)
	}
	if strings.Contains(stdout, "serve") {
		t.Errorf("bare kc help lists `serve` — it must be retired; got:\n%s", stdout)
	}
}

// TS-02-02: help / --help / -h all print help to stdout naming `kc`, exit 0, with no `serve` row.
func TestHelpVariantsExitZero(t *testing.T) {
	for _, args := range [][]string{{"help"}, {"--help"}, {"-h"}} {
		code, stdout, _ := runCLI(t, args)
		if code != 0 {
			t.Errorf("%v exit = %d, want 0", args, code)
		}
		if !strings.Contains(stdout, "Usage:") {
			t.Errorf("%v did not print help to stdout; got:\n%s", args, stdout)
		}
		if strings.Contains(stdout, "serve") {
			t.Errorf("%v help lists `serve` — it must be retired; got:\n%s", args, stdout)
		}
	}
}

// TS-02-03: `session --help` lists create/reconnect/attach to stdout, exit 0.
func TestSessionHelpListsSubcommands(t *testing.T) {
	code, stdout, _ := runCLI(t, []string{"session", "--help"})
	if code != 0 {
		t.Fatalf("session --help exit = %d, want 0", code)
	}
	for _, want := range []string{"create", "reconnect", "attach"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("session --help missing %q; got:\n%s", want, stdout)
		}
	}
}

// TS-02-04: an unknown command prints an error PLUS usage to STDERR, exit 2, and never serves.
func TestUnknownCommandExitsTwo(t *testing.T) {
	origRun := runServe
	t.Cleanup(func() { runServe = origRun })
	served := false
	runServe = func() error { served = true; return nil }

	code, _, stderr := runCLI(t, []string{"bogus"})
	if code != 2 {
		t.Fatalf("unknown command exit = %d, want 2", code)
	}
	if served {
		t.Error("an unknown command invoked serve — it must not")
	}
	// cobra prints the error line naming the bad command plus a `--help` pointer to stderr.
	if !strings.Contains(stderr, "unknown command") || !strings.Contains(stderr, "bogus") || !strings.Contains(stderr, "--help") {
		t.Errorf("unknown command must print an error + help pointer to stderr; got:\n%s", stderr)
	}
}

// TS-02-05: a bad flag on a parsed command is a usage error (exit 2). `serve` is gone, so this
// targets a still-parsed command (`session create`); the assertion is unchanged.
func TestBadFlagExitsTwo(t *testing.T) {
	code, _, _ := runCLI(t, []string{"session", "create", "--nope"})
	if code != 2 {
		t.Fatalf("session create --nope exit = %d, want 2 (usage error)", code)
	}
}

// TS-03-05 / TS-03-06 (was TS-02-06): with `sync` present but env still a plain parent (no
// RunE/Args), bare `kc env` AND `kc env bogus` both render the env help (listing `sync`) to
// stdout and exit 0 — the REAL cobra v1.9.1 behaviour for a plain parent with subcommands but no
// RunE/Args; neither exits 2.
func TestEnvPlainParentRendersHelp(t *testing.T) {
	for _, args := range [][]string{{"env"}, {"env", "bogus"}} {
		code, stdout, _ := runCLI(t, args)
		if code != 0 {
			t.Fatalf("%v exit = %d, want 0 (plain parent renders help, never exit 2)", args, code)
		}
		if !strings.Contains(stdout, "sync") {
			t.Errorf("%v did not render the env help listing `sync`; got:\n%s", args, stdout)
		}
	}
}

// TS-02-07: `session attach --help` is a `<cmd> --help` on a parsed leaf — cobra intercepts --help
// BEFORE RunE, prints usage to stdout, Execute() returns nil → exit 0, and Attach is NOT invoked.
func TestSessionAttachHelpExitsZero(t *testing.T) {
	origAttach := attachSession
	t.Cleanup(func() { attachSession = origAttach })
	attached := false
	attachSession = func(sessioncli.AttachDeps, []string) int { attached = true; return 0 }

	code, stdout, _ := runCLI(t, []string{"session", "attach", "--help"})
	if code != 0 {
		t.Fatalf("session attach --help exit = %d, want 0", code)
	}
	if attached {
		t.Error("session attach --help invoked Attach — cobra must intercept --help before RunE")
	}
	if !strings.Contains(stdout, "attach") {
		t.Errorf("session attach --help did not print usage to stdout; got:\n%s", stdout)
	}
}

// TS-02-08: `session bogus` trips the session parent's Args: cobra.NoArgs → usage error to stderr,
// exit 2 (consistent with `kc bogus`); the smart default must NOT run for a stray token.
func TestSessionBogusExitsTwo(t *testing.T) {
	origSmart := smartSession
	t.Cleanup(func() { smartSession = origSmart })
	smartCalls := 0
	smartSession = func(sessioncli.Deps) int { smartCalls++; return 0 }

	code, _, stderr := runCLI(t, []string{"session", "bogus"})
	if code != 2 {
		t.Fatalf("session bogus exit = %d, want 2 (usage error)", code)
	}
	if smartCalls != 0 {
		t.Error("session bogus ran the smart default — the stray token must be rejected instead")
	}
	// cobra reports the stray token as a usage error on stderr (an "unknown command" line naming
	// the bad token), consistent with the root-level `kc bogus` behaviour.
	if !strings.Contains(stderr, "unknown command") || !strings.Contains(stderr, "bogus") {
		t.Errorf("session bogus must print an error naming the stray token to stderr; got:\n%s", stderr)
	}
}

// TS-12-01: bare `kc session` (zero args) routes to the smartSession seam (NOT reconnect), exit
// code surfaced verbatim.
func TestBareSessionRoutesSmartDefault(t *testing.T) {
	origSmart, origReconnect := smartSession, reconnect
	t.Cleanup(func() { smartSession, reconnect = origSmart, origReconnect })
	smartCalls, reconnectCalls := 0, 0
	smartSession = func(sessioncli.Deps) int { smartCalls++; return 0 }
	reconnect = func(sessioncli.Deps) int { reconnectCalls++; return 0 }

	code, _, _ := runCLI(t, []string{"session"})
	if code != 0 {
		t.Fatalf("bare session exit = %d, want 0 (smartSession's code)", code)
	}
	if smartCalls != 1 {
		t.Errorf("bare session ran smartSession %d times, want exactly 1", smartCalls)
	}
	if reconnectCalls != 0 {
		t.Errorf("bare session ran reconnect %d times, want 0 (bare routes to the smart default)", reconnectCalls)
	}
}

// TS-12-03: `kc session --attach --no-attach` (and on create/reconnect) is a usage error → exit
// 2, and the action seam is NOT invoked.
func TestSessionBothTransportFlagsExitsTwo(t *testing.T) {
	for _, argv := range [][]string{
		{"session", "--attach", "--no-attach"},
		{"session", "create", "--attach", "--no-attach"},
		{"session", "reconnect", "--attach", "--no-attach"},
	} {
		t.Run(strings.Join(argv, " "), func(t *testing.T) {
			origSmart, origStart, origReconnect := smartSession, startSession, reconnect
			t.Cleanup(func() { smartSession, startSession, reconnect = origSmart, origStart, origReconnect })
			var calls int
			smartSession = func(sessioncli.Deps) int { calls++; return 0 }
			startSession = func(sessioncli.Deps) int { calls++; return 0 }
			reconnect = func(sessioncli.Deps) int { calls++; return 0 }

			code, _, _ := runCLI(t, argv)
			if code != 2 {
				t.Fatalf("%v exit = %d, want 2 (mutually-exclusive flags)", argv, code)
			}
			if calls != 0 {
				t.Errorf("%v invoked the action seam %d times, want 0 (the flag conflict is a usage error)", argv, calls)
			}
		})
	}
}

// TS-12-04: `kc session attach <name>` still routes to attachSession unchanged, and no transport
// flag is parsed (it carries none).
func TestSessionAttachUnchanged(t *testing.T) {
	origAttach := attachSession
	t.Cleanup(func() { attachSession = origAttach })
	var gotArgs []string
	attachSession = func(_ sessioncli.AttachDeps, args []string) int { gotArgs = args; return 3 }

	code, _, _ := runCLI(t, []string{"session", "attach", "mysess"})
	if code != 3 {
		t.Fatalf("session attach exit = %d, want 3 (Attach's code, unchanged)", code)
	}
	if !equalSlice(gotArgs, []string{"mysess"}) {
		t.Errorf("Attach received args %#v, want [mysess]", gotArgs)
	}
	// --attach is NOT a transport flag here: it is a positional, passed through verbatim.
	gotArgs = nil
	if code, _, _ := runCLI(t, []string{"session", "attach", "--no-attach"}); code != 3 {
		// `--no-attach` is not a registered flag on attach, so cobra would normally error; but attach
		// has no Args validator and Attach owns the count. A bad flag IS a cobra usage error (exit 2).
		// Either way attachSession must not silently mis-handle it. We assert it does not crash to 0.
		if code == 0 {
			t.Errorf("session attach --no-attach exit = 0, want a non-zero (no transport flags on attach)")
		}
	}
}

// TS-12-05: a single --attach (or --no-attach) threads the resolved Transport into the action seam's
// Deps.
func TestSessionSingleTransportFlagThreaded(t *testing.T) {
	cases := []struct {
		argv []string
		want sessioncli.Transport
	}{
		{[]string{"session", "--attach"}, sessioncli.TransportAttach},
		{[]string{"session", "--no-attach"}, sessioncli.TransportNoAttach},
		{[]string{"session"}, sessioncli.TransportAuto},
		{[]string{"session", "create", "--attach"}, sessioncli.TransportAttach},
		{[]string{"session", "reconnect", "--no-attach"}, sessioncli.TransportNoAttach},
	}
	for _, c := range cases {
		t.Run(strings.Join(c.argv, " "), func(t *testing.T) {
			origSmart, origStart, origReconnect := smartSession, startSession, reconnect
			t.Cleanup(func() { smartSession, startSession, reconnect = origSmart, origStart, origReconnect })
			var got sessioncli.Transport
			capture := func(d sessioncli.Deps) int { got = d.Transport; return 0 }
			smartSession, startSession, reconnect = capture, capture, capture

			if code, _, _ := runCLI(t, c.argv); code != 0 {
				t.Fatalf("%v exit = %d, want 0", c.argv, code)
			}
			if got != c.want {
				t.Errorf("%v threaded Transport = %v, want %v", c.argv, got, c.want)
			}
		})
	}
}

// --- slice 050: the --cwd launch-folder override flag (TS-04) ---

// TS-04-01: --cwd is a flag on bare `session` AND `session create`; reconnect/attach carry NONE, and
// the session parent has no persistent --cwd.
func TestLaunchCwdFlagPresence(t *testing.T) {
	session := findCmd(t, newRootCmd(), "session")
	if session.Flags().Lookup("cwd") == nil {
		t.Error("bare session must carry the --cwd flag (a create path)")
	}
	create := findCmd(t, session, "create")
	if create.Flags().Lookup("cwd") == nil {
		t.Error("session create must carry the --cwd flag")
	}
	for _, name := range []string{"reconnect", "attach"} {
		sub := findCmd(t, session, name)
		if sub.Flags().Lookup("cwd") != nil {
			t.Errorf("session %s must NOT carry the --cwd flag (create-only, WK-05)", name)
		}
	}
	// Not a PERSISTENT flag on the parent (else it would leak to reconnect/attach).
	if session.PersistentFlags().Lookup("cwd") != nil {
		t.Error("session must not carry a persistent --cwd flag")
	}
}

// TS-04-02: `session create --cwd /work/picked` threads LaunchCwdSet=true, LaunchCwd=/work/picked.
func TestLaunchCwdThreadedOnCreate(t *testing.T) {
	origStart := startSession
	t.Cleanup(func() { startSession = origStart })
	var got sessioncli.Deps
	startSession = func(d sessioncli.Deps) int { got = d; return 0 }

	if code, _, _ := runCLI(t, []string{"session", "create", "--cwd", "/work/picked"}); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !got.LaunchCwdSet || got.LaunchCwd != "/work/picked" {
		t.Errorf("create threaded LaunchCwdSet=%v LaunchCwd=%q, want true /work/picked", got.LaunchCwdSet, got.LaunchCwd)
	}
}

// TS-04-03: bare `session --cwd /work/x` threads the override into the smart-default seam's Deps.
func TestLaunchCwdThreadedOnBareSession(t *testing.T) {
	origSmart := smartSession
	t.Cleanup(func() { smartSession = origSmart })
	var got sessioncli.Deps
	smartSession = func(d sessioncli.Deps) int { got = d; return 0 }

	if code, _, _ := runCLI(t, []string{"session", "--cwd", "/work/x"}); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !got.LaunchCwdSet || got.LaunchCwd != "/work/x" {
		t.Errorf("bare session threaded LaunchCwdSet=%v LaunchCwd=%q, want true /work/x", got.LaunchCwdSet, got.LaunchCwd)
	}
}

// TS-04-04: `session create` with NO --cwd => LaunchCwdSet=false (absent flag shows the picker).
func TestLaunchCwdAbsentDefaultsUnset(t *testing.T) {
	origStart := startSession
	t.Cleanup(func() { startSession = origStart })
	var got sessioncli.Deps
	startSession = func(d sessioncli.Deps) int { got = d; return 0 }

	if code, _, _ := runCLI(t, []string{"session", "create"}); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if got.LaunchCwdSet {
		t.Errorf("create with no --cwd threaded LaunchCwdSet=true, want false (show the picker)")
	}
}

// TS-04-05: `session reconnect --cwd /work/x` is an unknown-flag usage error -> exit 2, and the
// reconnect seam is NOT invoked.
func TestLaunchCwdRejectedOnReconnect(t *testing.T) {
	origReconnect := reconnect
	t.Cleanup(func() { reconnect = origReconnect })
	calls := 0
	reconnect = func(sessioncli.Deps) int { calls++; return 0 }

	code, _, _ := runCLI(t, []string{"session", "reconnect", "--cwd", "/work/x"})
	if code != 2 {
		t.Fatalf("session reconnect --cwd exit = %d, want 2 (unknown-flag usage error)", code)
	}
	if calls != 0 {
		t.Errorf("reconnect seam invoked %d times, want 0 (the bad flag is rejected before RunE)", calls)
	}
}

// TS-04-06: `session create --cwd ""` (empty value present) threads LaunchCwdSet=true, LaunchCwd=""
// (presence via Flags().Changed, not emptiness).
func TestLaunchCwdEmptyValueStillSet(t *testing.T) {
	origStart := startSession
	t.Cleanup(func() { startSession = origStart })
	var got sessioncli.Deps
	startSession = func(d sessioncli.Deps) int { got = d; return 0 }

	if code, _, _ := runCLI(t, []string{"session", "create", "--cwd", ""}); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !got.LaunchCwdSet || got.LaunchCwd != "" {
		t.Errorf("--cwd \"\" threaded LaunchCwdSet=%v LaunchCwd=%q, want true \"\"", got.LaunchCwdSet, got.LaunchCwd)
	}
}

// --- TS-03: env sync command wiring ---

// TS-03-01: bare `env sync` calls the envSync seam once with the default mode "safe-sync" and
// surfaces its returned code verbatim through exit.
func TestEnvSyncDefaultMode(t *testing.T) {
	origEnvSync := envSync
	t.Cleanup(func() { envSync = origEnvSync })

	var calls int
	var gotMode string
	envSync = func(_ synccli.Deps, mode string) int { calls++; gotMode = mode; return 4 }

	code, _, _ := runCLI(t, []string{"env", "sync"})
	if code != 4 {
		t.Fatalf("env sync exit = %d, want 4 (the seam's code)", code)
	}
	if calls != 1 {
		t.Errorf("envSync called %d times, want 1", calls)
	}
	if gotMode != "safe-sync" {
		t.Errorf("envSync mode = %q, want safe-sync (the default)", gotMode)
	}
}

// TS-03-02: `env sync --mode full-sync` calls the seam with the explicit mode and surfaces its code.
func TestEnvSyncExplicitMode(t *testing.T) {
	origEnvSync := envSync
	t.Cleanup(func() { envSync = origEnvSync })

	var gotMode string
	envSync = func(_ synccli.Deps, mode string) int { gotMode = mode; return 0 }

	code, _, _ := runCLI(t, []string{"env", "sync", "--mode", "full-sync"})
	if code != 0 {
		t.Fatalf("env sync --mode full-sync exit = %d, want 0", code)
	}
	if gotMode != "full-sync" {
		t.Errorf("envSync mode = %q, want full-sync", gotMode)
	}
}

// TS-03-03: an invalid --mode is a usage error (exit 2) raised in the cli layer BEFORE the seam — the
// seam is never called, and a clear message is written to stderr. It is the COMMAND's own message: RunE
// exits through the seam and returns nil, so cobra appends no usage block to it (slice 081 — the
// command must not start dumping usage now that SilenceUsage is gone).
func TestEnvSyncInvalidModeExitsTwo(t *testing.T) {
	origEnvSync := envSync
	t.Cleanup(func() { envSync = origEnvSync })

	var calls int
	envSync = func(synccli.Deps, string) int { calls++; return 0 }

	code, stdout, stderr := runCLI(t, []string{"env", "sync", "--mode", "bogus"})
	if code != 2 {
		t.Fatalf("env sync --mode bogus exit = %d, want 2 (usage error)", code)
	}
	if calls != 0 {
		t.Error("env sync --mode bogus called the seam — validation must reject it first")
	}
	if !strings.Contains(stderr, "invalid --mode") || !strings.Contains(stderr, "bogus") {
		t.Errorf("invalid --mode must print a clear stderr message; got:\n%s", stderr)
	}
	if strings.Contains(stdout, "Usage:") {
		t.Errorf("env sync --mode bogus gained a usage block — the command reports itself and returns nil; got:\n%s", stdout)
	}
}

// --- TS-07: env rename command wiring ---

// TS-07-01: `worker env rename foo` calls the envRename seam once with the arg "foo" and surfaces
// its returned code verbatim through exit.
func TestEnvRenameWiring(t *testing.T) {
	origEnvRename := envRename
	t.Cleanup(func() { envRename = origEnvRename })

	var calls int
	var gotName string
	envRename = func(_ renamecli.Deps, name string) int { calls++; gotName = name; return 3 }

	code, _, _ := runCLI(t, []string{"env", "rename", "foo"})
	if code != 3 {
		t.Fatalf("env rename foo exit = %d, want 3 (the seam's code)", code)
	}
	if calls != 1 {
		t.Errorf("envRename called %d times, want 1", calls)
	}
	if gotName != "foo" {
		t.Errorf("envRename name = %q, want foo (passed through verbatim)", gotName)
	}
}

// TS-07-02: `worker env rename` (zero args) is an ExactArgs usage error → exit 2, printed to stderr,
// and the seam is NOT called.
func TestEnvRenameZeroArgsExitsTwo(t *testing.T) {
	origEnvRename := envRename
	t.Cleanup(func() { envRename = origEnvRename })

	var calls int
	envRename = func(renamecli.Deps, string) int { calls++; return 0 }

	code, _, _ := runCLI(t, []string{"env", "rename"})
	if code != 2 {
		t.Fatalf("env rename (zero args) exit = %d, want 2 (ExactArgs usage error)", code)
	}
	if calls != 0 {
		t.Error("env rename with zero args called the seam — ExactArgs must reject it first")
	}
}

// TS-07-03: `worker env rename a b` (extra args) is an ExactArgs usage error → exit 2, and the seam
// is NOT called.
func TestEnvRenameExtraArgsExitsTwo(t *testing.T) {
	origEnvRename := envRename
	t.Cleanup(func() { envRename = origEnvRename })

	var calls int
	envRename = func(renamecli.Deps, string) int { calls++; return 0 }

	code, _, _ := runCLI(t, []string{"env", "rename", "a", "b"})
	if code != 2 {
		t.Fatalf("env rename a b exit = %d, want 2 (ExactArgs usage error)", code)
	}
	if calls != 0 {
		t.Error("env rename with extra args called the seam — ExactArgs must reject it first")
	}
}

// TS-07-04: `worker env --help` lists BOTH sync and rename and exits 0.
func TestEnvHelpListsSyncAndRename(t *testing.T) {
	code, stdout, _ := runCLI(t, []string{"env", "--help"})
	if code != 0 {
		t.Fatalf("env --help exit = %d, want 0", code)
	}
	for _, want := range []string{"sync", "rename"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("env --help missing %q; got:\n%s", want, stdout)
		}
	}
}

// --- slice 074: the `kc project` category + execution verbs ---

// the `project` category lists the four execution verbs, each with a non-empty one-line summary,
// and carries no per-verb selection flags on the parent itself.
func TestProjectSubcommands(t *testing.T) {
	project := findCmd(t, newRootCmd(), "project")
	got := map[string]bool{}
	for _, c := range project.Commands() {
		got[c.Name()] = true
		if strings.TrimSpace(c.Short) == "" {
			t.Errorf("project subcommand %q must have a non-empty one-line summary", c.Name())
		}
	}
	for _, want := range []string{"setup", "build", "test", "lint"} {
		if !got[want] {
			t.Errorf("project subcommand %q missing; have %v", want, names(project.Commands()))
		}
	}
	if strings.TrimSpace(project.Short) == "" {
		t.Error("project category must have a non-empty one-line summary")
	}
}

// --project and -v/--verbose are registered PER execution verb, never as persistent flags on the
// parent (so task 03's `list`/`info` don't inherit them, keeping `kc project list --project x` a
// clean exit-2 unknown-flag error).
func TestProjectVerbFlagsPerVerb(t *testing.T) {
	project := findCmd(t, newRootCmd(), "project")
	for _, verb := range []string{"setup", "build", "test", "lint"} {
		sub := findCmd(t, project, verb)
		if sub.Flags().Lookup("project") == nil {
			t.Errorf("project %s must carry the --project flag", verb)
		}
		if sub.Flags().Lookup("verbose") == nil {
			t.Errorf("project %s must carry the --verbose flag", verb)
		}
		if sub.Flags().ShorthandLookup("v") == nil {
			t.Errorf("project %s must carry the -v shorthand for --verbose", verb)
		}
	}
	if project.PersistentFlags().Lookup("project") != nil {
		t.Error("project parent must NOT carry a persistent --project flag (it is per-verb)")
	}
	if project.PersistentFlags().Lookup("verbose") != nil {
		t.Error("project parent must NOT carry a persistent --verbose flag (it is per-verb)")
	}
}

// each execution verb routes to the projectRun seam with its own verb name, and the seam's code is
// surfaced verbatim through exit.
func TestProjectVerbWiring(t *testing.T) {
	orig := projectRun
	t.Cleanup(func() { projectRun = orig })

	for _, verb := range []string{"setup", "build", "test", "lint"} {
		var gotVerb string
		var calls int
		projectRun = func(_ projectcli.Deps, v string, _ []string, _ bool) int { calls++; gotVerb = v; return 7 }

		code, _, _ := runCLI(t, []string{"project", verb})
		if code != 7 {
			t.Fatalf("project %s exit = %d, want 7 (the seam's code)", verb, code)
		}
		if calls != 1 {
			t.Errorf("project %s called projectRun %d times, want 1", verb, calls)
		}
		if gotVerb != verb {
			t.Errorf("project %s threaded verb %q, want %q", verb, gotVerb, verb)
		}
	}
}

// --project is repeatable AND comma-splittable (WK-06): `--project a,b --project c` threads the
// union [a b c]; -v threads verbose=true. A default (no --project) threads an empty selection.
func TestProjectSelectionAndVerboseThreaded(t *testing.T) {
	orig := projectRun
	t.Cleanup(func() { projectRun = orig })

	var gotSel []string
	var gotVerbose bool
	projectRun = func(_ projectcli.Deps, _ string, sel []string, verbose bool) int {
		gotSel = sel
		gotVerbose = verbose
		return 0
	}

	if code, _, _ := runCLI(t, []string{"project", "build", "--project", "a,b", "--project", "c", "-v"}); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !equalSlice(gotSel, []string{"a", "b", "c"}) {
		t.Errorf("threaded selection = %#v, want [a b c] (repeatable + comma union)", gotSel)
	}
	if !gotVerbose {
		t.Error("-v did not thread verbose=true")
	}

	gotSel, gotVerbose = []string{"sentinel"}, true
	if code, _, _ := runCLI(t, []string{"project", "test"}); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(gotSel) != 0 {
		t.Errorf("default threaded selection = %#v, want empty (all components)", gotSel)
	}
	if gotVerbose {
		t.Error("default threaded verbose=true, want false")
	}
}

// a stray positional arg or an unknown flag on an execution verb is a cobra usage error (exit 2),
// raised before the seam runs.
func TestProjectVerbUsageErrors(t *testing.T) {
	orig := projectRun
	t.Cleanup(func() { projectRun = orig })
	var calls int
	projectRun = func(projectcli.Deps, string, []string, bool) int { calls++; return 0 }

	for _, argv := range [][]string{
		{"project", "build", "--nope"},
		{"project", "build", "stray"},
	} {
		code, _, _ := runCLI(t, argv)
		if code != 2 {
			t.Errorf("%v exit = %d, want 2 (usage error)", argv, code)
		}
	}
	if calls != 0 {
		t.Errorf("projectRun called %d times, want 0 (usage errors reject before the seam)", calls)
	}
}

// bare `kc project`, `kc project --help`, and a stray `kc project <unknown>` all render the project
// help (listing the verbs) and exit 0 — the plain-parent behaviour it shares with `env` (a plain
// parent with subcommands but no RunE/Args does not error on a stray token, cobra v1.9.1).
func TestBareProjectRendersHelp(t *testing.T) {
	for _, argv := range [][]string{{"project"}, {"project", "--help"}, {"project", "bogus"}} {
		code, stdout, _ := runCLI(t, argv)
		if code != 0 {
			t.Fatalf("%v exit = %d, want 0 (plain parent renders help)", argv, code)
		}
		for _, want := range []string{"setup", "build", "test", "lint"} {
			if !strings.Contains(stdout, want) {
				t.Errorf("%v help did not list verb %q; got:\n%s", argv, want, stdout)
			}
		}
	}
}

// --- slice 074 task 03: the `list`/`info` introspection verbs ---

// the `project` category also lists `list` and `info`, each with a non-empty one-line summary.
func TestProjectIntrospectSubcommands(t *testing.T) {
	project := findCmd(t, newRootCmd(), "project")
	for _, want := range []string{"list", "info"} {
		sub := findCmd(t, project, want)
		if strings.TrimSpace(sub.Short) == "" {
			t.Errorf("project subcommand %q must have a non-empty one-line summary", want)
		}
	}
}

// `list` and `info` are whole-repo introspection: they carry NEITHER --project NOR -v/--verbose, so
// `kc project list --project x` is a clean unknown-flag usage error (exit 2), not an inherited flag.
func TestProjectIntrospectVerbsHaveNoSelectionFlags(t *testing.T) {
	project := findCmd(t, newRootCmd(), "project")
	for _, verb := range []string{"list", "info"} {
		sub := findCmd(t, project, verb)
		for _, flag := range []string{"project", "verbose"} {
			if sub.Flags().Lookup(flag) != nil {
				t.Errorf("project %s must NOT carry the --%s flag (whole-repo introspection)", verb, flag)
			}
		}
		if sub.Flags().ShorthandLookup("v") != nil {
			t.Errorf("project %s must NOT carry the -v shorthand", verb)
		}
	}
}

// `list` routes to the projectList seam and `info` to the projectInfo seam; each surfaces the seam's
// code verbatim through exit, and one does not invoke the other.
func TestProjectIntrospectWiring(t *testing.T) {
	origList, origInfo := projectList, projectInfo
	t.Cleanup(func() { projectList, projectInfo = origList, origInfo })

	var listCalls, infoCalls int
	projectList = func(projectcli.Deps, bool) int { listCalls++; return 5 }
	projectInfo = func(projectcli.Deps) int { infoCalls++; return 6 }

	if code, _, _ := runCLI(t, []string{"project", "list"}); code != 5 {
		t.Fatalf("project list exit = %d, want 5 (projectList's code)", code)
	}
	if listCalls != 1 || infoCalls != 0 {
		t.Errorf("project list: listCalls=%d infoCalls=%d, want 1 and 0", listCalls, infoCalls)
	}

	listCalls, infoCalls = 0, 0
	if code, _, _ := runCLI(t, []string{"project", "info"}); code != 6 {
		t.Fatalf("project info exit = %d, want 6 (projectInfo's code)", code)
	}
	if infoCalls != 1 || listCalls != 0 {
		t.Errorf("project info: infoCalls=%d listCalls=%d, want 1 and 0", infoCalls, listCalls)
	}
}

// a stray positional or an unknown flag (`--project`) on `list`/`info` is a cobra usage error (exit
// 2), raised before the seam runs.
func TestProjectIntrospectUsageErrors(t *testing.T) {
	origList, origInfo := projectList, projectInfo
	t.Cleanup(func() { projectList, projectInfo = origList, origInfo })
	var calls int
	projectList = func(projectcli.Deps, bool) int { calls++; return 0 }
	projectInfo = func(projectcli.Deps) int { calls++; return 0 }

	for _, argv := range [][]string{
		{"project", "list", "--project", "x"},
		{"project", "list", "stray"},
		{"project", "info", "--project", "x"},
		{"project", "info", "stray"},
	} {
		code, _, _ := runCLI(t, argv)
		if code != 2 {
			t.Errorf("%v exit = %d, want 2 (usage error)", argv, code)
		}
	}
	if calls != 0 {
		t.Errorf("seam called %d times, want 0 (usage errors reject before the seam)", calls)
	}
}

// `kc project list` carries the --output flag (json machine-readable mode) and threads its value to
// the seam's jsonOutput bool (json ⇒ true, absent ⇒ false); `info` carries NO --output flag (the
// slice scopes json to `list` only).
func TestProjectListOutputFlag(t *testing.T) {
	project := findCmd(t, newRootCmd(), "project")
	if findCmd(t, project, "list").Flags().Lookup("output") == nil {
		t.Errorf("project list must carry the --output flag")
	}
	if findCmd(t, project, "info").Flags().Lookup("output") != nil {
		t.Errorf("project info must NOT carry the --output flag (list-only)")
	}

	origList := projectList
	t.Cleanup(func() { projectList = origList })
	var gotJSON bool
	projectList = func(_ projectcli.Deps, jsonOutput bool) int { gotJSON = jsonOutput; return 0 }

	if code, _, _ := runCLI(t, []string{"project", "list", "--output", "json"}); code != 0 {
		t.Fatalf("project list --output json exit = %d, want 0", code)
	}
	if !gotJSON {
		t.Errorf("project list --output json must thread jsonOutput=true to the seam")
	}

	gotJSON = true
	if code, _, _ := runCLI(t, []string{"project", "list"}); code != 0 {
		t.Fatalf("project list exit = %d, want 0", code)
	}
	if gotJSON {
		t.Errorf("project list without --output must thread jsonOutput=false to the seam")
	}
}

// --- cexec symlink precedence (pre-cobra short-circuit) ---

// TS-03-01 / TS-03-02: isCexecSymlink recognises the symlink basename and rejects the worker name.
func TestIsCexecSymlink(t *testing.T) {
	cases := []struct {
		argv0 string
		want  bool
	}{
		{"cexec", true},
		{"/opt/kubecoder/bin/cexec", true},
		{"/opt/kubecoder/bin/worker", false},
		{"worker", false},
	}
	for _, c := range cases {
		if got := isCexecSymlink(c.argv0); got != c.want {
			t.Errorf("isCexecSymlink(%q) = %v, want %v", c.argv0, got, c.want)
		}
	}
}

// TS-03-03: the symlink short-circuit passes os.Args[1:] to cexec.Run verbatim, taking precedence
// over cobra — and a bare symlink yields [] (→ cexec.Run missing-container → 255, NOT serve).
func TestSymlinkShortCircuitArgOffset(t *testing.T) {
	cases := []struct {
		name string
		args []string
		want []string
	}{
		{"full form", []string{"cexec", "toolbox", "echo", "hi"}, []string{"toolbox", "echo", "hi"}},
		{"full path", []string{"/opt/kubecoder/bin/cexec", "esp-idf", "build"}, []string{"esp-idf", "build"}},
		{"bare symlink", []string{"cexec"}, []string{}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if !isCexecSymlink(c.args[0]) {
				t.Fatalf("isCexecSymlink(%q) = false, want true", c.args[0])
			}
			got := c.args[1:]
			if !equalSlice(got, c.want) {
				t.Errorf("symlink argv offset = %#v, want %#v", got, c.want)
			}
		})
	}
}

// --- TS-06: session command wiring ---

// TS-06-01: create → StartSession, reconnect → Reconnect, bare session → SmartSession; the returned
// code is surfaced verbatim.
func TestSessionWiring(t *testing.T) {
	origSmart, origStart, origReconnect := smartSession, startSession, reconnect
	t.Cleanup(func() { smartSession, startSession, reconnect = origSmart, origStart, origReconnect })

	var smartCalls, startCalls, reconnectCalls int
	smartSession = func(sessioncli.Deps) int { smartCalls++; return 5 }
	startSession = func(sessioncli.Deps) int { startCalls++; return 7 }
	reconnect = func(sessioncli.Deps) int { reconnectCalls++; return 9 }

	if code, _, _ := runCLI(t, []string{"session", "create"}); code != 7 {
		t.Errorf("session create exit = %d, want 7 (StartSession's code)", code)
	}
	if startCalls != 1 {
		t.Errorf("StartSession called %d times, want 1", startCalls)
	}

	if code, _, _ := runCLI(t, []string{"session", "reconnect"}); code != 9 {
		t.Errorf("session reconnect exit = %d, want 9 (Reconnect's code)", code)
	}
	if reconnectCalls != 1 {
		t.Errorf("Reconnect called %d times, want 1 (the reconnect subcommand only)", reconnectCalls)
	}

	if code, _, _ := runCLI(t, []string{"session"}); code != 5 {
		t.Errorf("bare session exit = %d, want 5 (SmartSession's code)", code)
	}
	if smartCalls != 1 {
		t.Errorf("SmartSession called %d times, want 1 (bare session routes to the smart default)", smartCalls)
	}
}

// TS-06-02: session attach <name> passes the positional through to Attach and surfaces its code.
func TestSessionAttachWiring(t *testing.T) {
	origAttach := attachSession
	t.Cleanup(func() { attachSession = origAttach })

	var gotArgs []string
	attachSession = func(_ sessioncli.AttachDeps, args []string) int { gotArgs = args; return 3 }

	code, _, _ := runCLI(t, []string{"session", "attach", "mysess"})
	if code != 3 {
		t.Fatalf("session attach exit = %d, want 3 (Attach's code)", code)
	}
	if !equalSlice(gotArgs, []string{"mysess"}) {
		t.Errorf("Attach received args %#v, want [mysess]", gotArgs)
	}
}

// --- TS-01: mode selection by argv[0] basename (the dispatch function) ---

// runDispatch drives the extracted dispatch() with the given argv, capturing the exit code routed
// through the package-level `exit` seam (the only exit mechanism) and restoring it after. dispatch
// takes argv explicitly, so no os.Args mutation is needed. The cobra arm writes its help to the
// process stdout/stderr; runDispatch redirects both to a pipe-backed discard for the call so the
// help render does not pollute `go test` output (these tests assert the routed seam + exit code +
// never-serves, not the help-text content — the runCLI harness covers that under the same `kc`
// tree). The redirect swaps the process-global os.Stdout/os.Stderr, so its callers must NOT be run
// with t.Parallel() — they share that global within the package's serial run (guaranteed today; the
// -race build is clean).
//
// dispatch also installs the mode's slog channel (D155), and slog.SetDefault is process-global — so
// runDispatch restores the whole logging state in the SAME defer that restores the stdio swap.
// Without that, every dispatch-driven test would leave the package's default channel pointing at the
// handler dispatch installed — a silentHandler (a `kc` argv) or a TextHandler bound to the devNull
// file this harness closes moments later (a `worker` argv) — for every later test in the package.
//
// Restoring the default LOGGER is not enough, and this is the subtle half: slog.SetDefault ALSO
// re-points the stdlib `log` package's output at a handlerWriter wrapping the new handler, and zeroes
// log's flags. Putting the original logger back does NOT undo that — SetDefault skips the log
// rewiring precisely when the logger it installs carries slog's built-in defaultHandler, which is
// what the pre-test default holds. And that built-in handler emits THROUGH log.Output, so a
// logger-only restore leaves slog.Default() alive-looking but writing into the handler dispatch
// installed. So log's writer + flags are restored explicitly, after the SetDefault (which may itself
// have rewired them).
//
// The installed logger is RETURNED (captured before the restore) so a test can assert on the channel
// dispatch actually selected.
func runDispatch(t *testing.T, argv []string) (code int, exited bool, logger *slog.Logger) {
	t.Helper()
	origExit := exit
	t.Cleanup(func() { exit = origExit })
	exit = func(c int) { exited = true; code = c }

	origStdout, origStderr := os.Stdout, os.Stderr
	origLogger := slog.Default()
	origLogWriter, origLogFlags := log.Writer(), log.Flags()
	devNull, err := os.OpenFile(os.DevNull, os.O_WRONLY, 0)
	if err != nil {
		t.Fatalf("open %s: %v", os.DevNull, err)
	}
	os.Stdout, os.Stderr = devNull, devNull
	defer func() {
		os.Stdout, os.Stderr = origStdout, origStderr
		slog.SetDefault(origLogger)
		log.SetOutput(origLogWriter)
		log.SetFlags(origLogFlags)
		_ = devNull.Close()
	}()

	dispatch(argv)
	return code, exited, slog.Default()
}

// TS-01-01 / TS-01-02: invoked as `worker`, dispatch routes straight to the runServe seam (no cobra,
// no help) and maps its result — nil → exit 0, error → exit 1 (NEVER the cobra usage→2 path).
func TestDispatchWorkerNameServes(t *testing.T) {
	cases := []struct {
		name     string
		argv0    string
		runErr   error
		wantCode int
	}{
		{"bare worker, clean return", "worker", nil, 0},
		{"full path worker, clean return", "/opt/kubecoder/bin/worker", nil, 0},
		{"worker, run() error → exit 1", "worker", errTest, 1},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			origRun := runServe
			t.Cleanup(func() { runServe = origRun })
			var served int
			runServe = func() error { served++; return c.runErr }

			code, exited, _ := runDispatch(t, []string{c.argv0})
			if !exited {
				t.Fatalf("dispatch(%q) did not call exit; want exit %d", c.argv0, c.wantCode)
			}
			if served != 1 {
				t.Errorf("dispatch(%q) called runServe %d times, want exactly 1", c.argv0, served)
			}
			if code != c.wantCode {
				t.Errorf("dispatch(%q) exit = %d, want %d", c.argv0, code, c.wantCode)
			}
			if c.runErr != nil && code == 2 {
				t.Errorf("dispatch(%q) run() error collapsed into the usage→2 path; want exit 1", c.argv0)
			}
		})
	}
}

// TS-01-03 / TS-01-04: invoked as `kc` (or ANY other non-`worker`, non-`cexec` basename), dispatch
// builds the cobra CLI, prints help, and exits 0 — it NEVER serves. Only the exact name `worker`
// serves, so an unknown basename must not fall through to the daemon (footgun-guard).
func TestDispatchNonWorkerNameRoutesToCLI(t *testing.T) {
	for _, argv0 := range []string{"kc", "/opt/kubecoder/bin/kc", "someothername"} {
		t.Run(argv0, func(t *testing.T) {
			origRun := runServe
			t.Cleanup(func() { runServe = origRun })
			served := false
			runServe = func() error { served = true; return nil }

			code, exited, _ := runDispatch(t, []string{argv0})
			if !exited {
				t.Fatalf("dispatch(%q) did not call exit", argv0)
			}
			if served {
				t.Errorf("dispatch(%q) invoked serve — only the `worker` name may serve", argv0)
			}
			if code != 0 {
				t.Errorf("dispatch(%q) (bare, no subcommand) exit = %d, want 0 (help render)", argv0, code)
			}
		})
	}
}

// TS-01-05: the cexec short-circuit fires FIRST (before the worker/kc branch) and passes argv[1:]
// verbatim to the cexecRun seam, returning its code; cobra is never built.
func TestDispatchCexecShortCircuit(t *testing.T) {
	cases := []struct {
		name string
		argv []string
		want []string
	}{
		{"full form", []string{"cexec", "toolbox", "echo", "hi"}, []string{"toolbox", "echo", "hi"}},
		{"full path", []string{"/opt/kubecoder/bin/cexec", "esp-idf", "build"}, []string{"esp-idf", "build"}},
		{"bare symlink", []string{"cexec"}, []string{}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			origCexec, origRun := cexecRun, runServe
			t.Cleanup(func() { cexecRun, runServe = origCexec, origRun })
			var gotArgv []string
			cexecRun = func(_ cexec.Deps, argv []string) int { gotArgv = argv; return 42 }
			served := false
			runServe = func() error { served = true; return nil }

			code, exited, _ := runDispatch(t, c.argv)
			if !exited {
				t.Fatalf("dispatch(%v) did not call exit", c.argv)
			}
			if served {
				t.Errorf("dispatch(%v) invoked serve — the cexec short-circuit must take precedence", c.argv)
			}
			if !equalSlice(gotArgv, c.want) {
				t.Errorf("dispatch(%v) passed cexecRun %#v, want %#v (verbatim argv[1:])", c.argv, gotArgv, c.want)
			}
			if code != 42 {
				t.Errorf("dispatch(%v) exit = %d, want 42 (cexecRun's code surfaced verbatim)", c.argv, code)
			}
		})
	}
}

// TS-01: an empty argv (only reachable from a test) must NOT panic — it routes to the CLI arm and
// never serves.
func TestDispatchEmptyArgvRoutesToCLI(t *testing.T) {
	origRun := runServe
	t.Cleanup(func() { runServe = origRun })
	served := false
	runServe = func() error { served = true; return nil }

	code, exited, _ := runDispatch(t, []string{})
	if !exited {
		t.Fatal("dispatch([]) did not call exit (it must route to the CLI, not panic)")
	}
	if served {
		t.Error("dispatch([]) invoked serve — an empty argv must never serve")
	}
	if code != 0 {
		t.Errorf("dispatch([]) exit = %d, want 0 (CLI help render)", code)
	}
}

// --- TS-09: cexec carve-out through the CONSTRUCTED cobra command ---

// TS-09-01..04: under DisableFlagParsing cobra does NOT swallow -h/--help/-- — the raw post-cexec
// argv reaches the cexec entrypoint verbatim in every case.
func TestCexecArgvVerbatimThroughCobra(t *testing.T) {
	origCexec := cexecRun
	t.Cleanup(func() { cexecRun = origCexec })

	cases := []struct {
		args []string
		want []string
	}{
		{[]string{"cexec", "--help"}, []string{"--help"}},
		{[]string{"cexec", "-h"}, []string{"-h"}},
		{[]string{"cexec", "c", "--", "--help"}, []string{"c", "--", "--help"}},
		{[]string{"cexec", "c", "--help"}, []string{"c", "--help"}},
	}
	for _, c := range cases {
		t.Run(strings.Join(c.args, " "), func(t *testing.T) {
			var got []string
			cexecRun = func(_ cexec.Deps, argv []string) int { got = argv; return 0 }
			runCLI(t, c.args)
			if !equalSlice(got, c.want) {
				t.Errorf("cexec entrypoint received %#v, want %#v (cobra must not touch it)", got, c.want)
			}
		})
	}
}

// TS-09-05: end-to-end with the REAL cexec entrypoint (cexec.Run) but a buffer-backed Deps — a
// leading --help/-h prints cexec Usage() to that buffer and exits 0 (the Q2 short-circuit), while a
// post-container --help flows into RemoteArgv verbatim (no help short-circuit; it then needs
// discovery, which the faked seams fail → setup error 255, never the help 0).
func TestCexecLeadingHelpThroughCobra(t *testing.T) {
	origDeps := cexecDeps
	t.Cleanup(func() { cexecDeps = origDeps })

	var out bytes.Buffer
	cexecDeps = func() cexec.Deps {
		out.Reset()
		return cexec.Deps{
			Out:       &out,
			Err:       &bytes.Buffer{},
			Term:      func() cexec.TermState { return cexec.TermState{} },
			Env:       map[string]string{},
			PodName:   func() (string, error) { return "", nil }, // discovery fails → 255 if reached
			Namespace: func() (string, error) { return "", nil },
			ConfigOK:  func() error { return nil },
		}
	}

	for _, args := range [][]string{{"cexec", "--help"}, {"cexec", "-h"}} {
		code, _, _ := runCLI(t, args)
		if code != 0 {
			t.Errorf("%v exit = %d, want 0 (leading help)", args, code)
		}
		// The grammar prints Usage() and — because cobra never renders THIS help (DisableFlagParsing) —
		// the manual footer every other `kc <cmd> -h` inherits from the root's usage template (slice 084).
		if want := cexec.Usage() + "\n" + manual.Footer; out.String() != want {
			t.Errorf("%v Out = %q, want cexec.Usage()+newline+the manual footer", args, out.String())
		}
		if n := strings.Count(out.String(), manual.URL); n != 1 {
			t.Errorf("%v printed the manual footer %d times, want exactly 1", args, n)
		}
	}

	// A post-container --help is NOT a help request: parse keeps it in RemoteArgv, so Run proceeds
	// to discovery (faked PodName returns empty) → setup error 255, never the help short-circuit's 0.
	code, _, _ := runCLI(t, []string{"cexec", "c", "--help"})
	if code != 255 {
		t.Errorf("cexec c --help exit = %d, want 255 (post-container --help is NOT a help request)", code)
	}
	if strings.Contains(out.String(), "Usage:") {
		t.Errorf("cexec c --help printed Usage() — a post-container --help must NOT short-circuit to help")
	}
}

// --- slice 084: the manual footer on every help surface ---

// The footer rides the root's usage template, so it must land on EVERY help surface the CLI exposes:
// bare `kc`, `kc help`, `kc --help`, `kc -h`, a leaf's `--help`, a bare category, and `kc help
// <cmd>` — for a command at any depth, and for the DisableFlagParsing `cexec` (whose cobra help is
// its Long). It must appear exactly once: a duplicate would mean the footer got baked into a
// command's own text as well as the template.
//
// The ONE surface not in this matrix is `kc cexec -h`, which cobra never renders (its `-h` goes
// straight to the grammar) and which therefore needs a buffer-backed cexec.Deps to observe:
// TestCexecLeadingHelpThroughCobra asserts the footer there. Between the two, no `kc <cmd> -h` is
// left without it.
func TestManualFooterOnEveryHelpSurface(t *testing.T) {
	for _, argv := range [][]string{
		{},                                   // bare kc
		{"help"},                             // the built-in help command
		{"--help"},                           // the root's help flag
		{"-h"},                               // its shorthand
		{"session"},                          // a category with a RunE… (see below)
		{"session", "--help"},                // …and its explicit help
		{"session", "create", "--help"},      // a leaf, one level down
		{"session", "create-headless", "-h"}, // a leaf's shorthand
		{"env"},                              // a bare (plain-parent) category
		{"env", "sync", "--help"},            // a leaf under it
		{"project", "--help"},                // the project category
		{"project", "build", "--help"},       // a factory-built verb
		{"help", "cexec"},                    // cexec's cobra help (its Long)
	} {
		t.Run(strings.Join(argv, " "), func(t *testing.T) {
			// Bare `kc session` runs the smart default rather than rendering help — stub the seam so the
			// test never reaches tmux, and assert on the help it prints for the OTHER surfaces.
			origSmart := smartSession
			t.Cleanup(func() { smartSession = origSmart })
			smartSession = func(sessioncli.Deps) int { return 0 }

			code, stdout, _ := runCLI(t, argv)
			if code != 0 {
				t.Fatalf("%v exit = %d, want 0", argv, code)
			}
			if len(argv) == 1 && argv[0] == "session" {
				return // the smart default, not a help render — it has no footer to carry.
			}
			if n := strings.Count(stdout, "Full manual: "+manual.URL); n != 1 {
				t.Errorf("%v printed the manual footer %d times, want exactly 1; got:\n%s", argv, n, stdout)
			}
		})
	}
}

// The footer also rides the usage block cobra prints on a usage error (exit 2), so an operator who
// mistypes a flag is pointed at the manual too. NOTE the writer: cobra sends the usage block through
// the ROOT's OUT writer, which this harness binds to the stdout buffer (production binds none, so it
// falls back to os.Stderr — see the newRootCmd doc comment); the error line goes to stderr either way.
func TestManualFooterOnUsageErrorBlock(t *testing.T) {
	code, stdout, stderr := runCLI(t, []string{"session", "create", "--nope"})
	if code != 2 {
		t.Fatalf("session create --nope exit = %d, want 2 (usage error)", code)
	}
	if !strings.Contains(stderr, "unknown flag") {
		t.Errorf("the usage error must print its diagnostic to stderr; got:\n%s", stderr)
	}
	if !strings.Contains(stdout, "Full manual: "+manual.URL) {
		t.Errorf("the usage block printed on a usage error must carry the manual footer; got:\n%s", stdout)
	}
}

// The `worker` invocation name has NO help and must not grow one: the footer is a `kc`-CLI concern.
// dispatch's `worker` arm serves without ever building the cobra tree, so a bare `worker` prints
// nothing at all — asserted here via the runServe seam (it serves; it does not render help).
func TestWorkerNameStillHasNoHelp(t *testing.T) {
	origRun := runServe
	t.Cleanup(func() { runServe = origRun })
	served := 0
	runServe = func() error { served++; return nil }

	code, exited, _ := runDispatch(t, []string{"worker"})
	if !exited || code != 0 {
		t.Fatalf("dispatch(worker) exit = %d (exited=%v), want 0", code, exited)
	}
	if served != 1 {
		t.Errorf("dispatch(worker) served %d times, want 1 (it must serve, never render help)", served)
	}
}

// --- helpers ---

var errTest = errStr("scripted run() failure")

type errStr string

func (e errStr) Error() string { return string(e) }

func names(cmds []*cobra.Command) []string {
	out := make([]string, 0, len(cmds))
	for _, c := range cmds {
		out = append(out, c.Name())
	}
	return out
}

// findCmd returns the named direct subcommand of parent, failing the test if it is absent.
func findCmd(t *testing.T, parent *cobra.Command, name string) *cobra.Command {
	t.Helper()
	for _, c := range parent.Commands() {
		if c.Name() == name {
			return c
		}
	}
	t.Fatalf("command %q not found under %q (have %v)", name, parent.Name(), names(parent.Commands()))
	return nil
}

func equalSlice(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}
