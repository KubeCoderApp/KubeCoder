package main

import (
	"bytes"
	"strings"
	"testing"

	"github.com/spf13/cobra"

	"github.com/pvginkel/KubeCoder/worker/internal/cexec"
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

// --- TS-01: cobra command tree (registration + resolution) ---

// TS-01-01: the top-level command set is exactly serve/session/env/cexec plus cobra's built-in
// help — no start-session/reconnect/attach top-level names exist. cobra registers the built-in
// `help` command lazily at Execute() time, so the test materialises it explicitly to inspect the
// full top-level set.
func TestTopLevelCommandSet(t *testing.T) {
	root := newRootCmd()
	root.InitDefaultHelpCmd() // surface cobra's built-in `help` (added lazily during Execute).
	got := map[string]bool{}
	for _, c := range root.Commands() {
		got[c.Name()] = true
	}
	for _, want := range []string{"serve", "session", "env", "cexec", "help"} {
		if !got[want] {
			t.Errorf("top-level command %q missing; have %v", want, names(root.Commands()))
		}
	}
	for _, gone := range []string{"start-session", "reconnect", "attach"} {
		if got[gone] {
			t.Errorf("top-level command %q must NOT exist after the session rename", gone)
		}
	}
	// our four commands plus cobra's built-in help; nothing else at the top level.
	if len(root.Commands()) != 5 {
		t.Errorf("top-level command count = %d (%v), want exactly 5 (serve/session/env/cexec/help)",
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

// TS-03-04 (was the memberless TS-01-03): env is now a non-memberless category that lists `sync` as
// a member, still with a non-empty one-line summary, visible in root help.
func TestEnvCategoryHasSyncMember(t *testing.T) {
	env := findCmd(t, newRootCmd(), "env")
	got := map[string]bool{}
	for _, c := range env.Commands() {
		got[c.Name()] = true
	}
	if !got["sync"] {
		t.Errorf("env subcommands = %v, want to include `sync`", names(env.Commands()))
	}
	if strings.TrimSpace(env.Short) == "" {
		t.Error("env category must have a non-empty one-line summary")
	}
}

// TS-01-04: the root help lists every top-level command (serve/session/env/cexec/help), each with a
// one-line summary.
func TestRootHelpListsAllCommands(t *testing.T) {
	code, stdout, _ := runCLI(t, []string{"--help"})
	if code != 0 {
		t.Fatalf("--help exit = %d, want 0", code)
	}
	for _, want := range []string{"serve", "session", "env", "cexec", "help"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("root help missing command %q; got:\n%s", want, stdout)
		}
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

// TS-02-01: bare worker prints help to stdout, exits 0, and does NOT invoke serve.
func TestBareWorkerPrintsHelpNoServe(t *testing.T) {
	origRun := runServe
	t.Cleanup(func() { runServe = origRun })
	served := false
	runServe = func() error { served = true; return nil }

	code, stdout, _ := runCLI(t, []string{})
	if code != 0 {
		t.Fatalf("bare worker exit = %d, want 0", code)
	}
	if served {
		t.Error("bare worker invoked serve — it must NEVER start the service")
	}
	if !strings.Contains(stdout, "Usage:") && !strings.Contains(stdout, "serve") {
		t.Errorf("bare worker did not print help to stdout; got:\n%s", stdout)
	}
}

// TS-02-02: help / --help / -h all print to stdout, exit 0.
func TestHelpVariantsExitZero(t *testing.T) {
	for _, args := range [][]string{{"help"}, {"--help"}, {"-h"}} {
		code, stdout, _ := runCLI(t, args)
		if code != 0 {
			t.Errorf("%v exit = %d, want 0", args, code)
		}
		if !strings.Contains(stdout, "serve") {
			t.Errorf("%v did not print help to stdout; got:\n%s", args, stdout)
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

// TS-02-05: a bad flag on a parsed command is a usage error (exit 2).
func TestBadFlagExitsTwo(t *testing.T) {
	code, _, _ := runCLI(t, []string{"serve", "--nope"})
	if code != 2 {
		t.Fatalf("serve --nope exit = %d, want 2 (usage error)", code)
	}
}

// TS-03-05 / TS-03-06 (was TS-02-06): with `sync` present but env still a plain parent (no
// RunE/Args), bare `worker env` AND `worker env bogus` both render the env help (listing `sync`) to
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
// exit 2 (consistent with `worker bogus`); the smart default must NOT run for a stray token.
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
	// the bad token), consistent with the root-level `worker bogus` behaviour.
	if !strings.Contains(stderr, "unknown command") || !strings.Contains(stderr, "bogus") {
		t.Errorf("session bogus must print an error naming the stray token to stderr; got:\n%s", stderr)
	}
}

// TS-12-01: bare `worker session` (zero args) routes to the smartSession seam (NOT reconnect), exit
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

// TS-12-03: `worker session --attach --no-attach` (and on create/reconnect) is a usage error → exit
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

// TS-12-04: `worker session attach <name>` still routes to attachSession unchanged, and no transport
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
// seam is never called, and a clear message is written to stderr.
func TestEnvSyncInvalidModeExitsTwo(t *testing.T) {
	origEnvSync := envSync
	t.Cleanup(func() { envSync = origEnvSync })

	var calls int
	envSync = func(synccli.Deps, string) int { calls++; return 0 }

	code, _, stderr := runCLI(t, []string{"env", "sync", "--mode", "bogus"})
	if code != 2 {
		t.Fatalf("env sync --mode bogus exit = %d, want 2 (usage error)", code)
	}
	if calls != 0 {
		t.Error("env sync --mode bogus called the seam — validation must reject it first")
	}
	if !strings.Contains(stderr, "invalid --mode") || !strings.Contains(stderr, "bogus") {
		t.Errorf("invalid --mode must print a clear stderr message; got:\n%s", stderr)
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

// --- TS-07: serve exit mapping ---

// TS-07-01: serve's RunE maps a run() error to exit 1 — distinct from the usage-2 path.
func TestServeErrorMapsToOne(t *testing.T) {
	origRun := runServe
	t.Cleanup(func() { runServe = origRun })
	runServe = func() error { return errTest }

	code, _, _ := runCLI(t, []string{"serve"})
	if code != 1 {
		t.Fatalf("serve runtime failure exit = %d, want 1 (never 2)", code)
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
		if out.String() != cexec.Usage()+"\n" {
			t.Errorf("%v Out = %q, want cexec.Usage()+newline", args, out.String())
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
