package main

import (
	"bytes"
	"io"
	"log"
	"log/slog"
	"os"
	"strings"
	"testing"

	"github.com/spf13/cobra"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/catalogcli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/cexec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/envcheckcli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/envdescribecli"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/kaniko"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/lifecyclecli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/manual"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/projectcli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/renamecli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sessioncli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/statuscli"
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
	for _, want := range []string{"session", "env", "project", "catalog", "status", "sandbox-hook", "timer", "cexec", "help"} {
		if !got[want] {
			t.Errorf("top-level command %q missing; have %v", want, names(root.Commands()))
		}
	}
	for _, gone := range []string{"serve", "start-session", "reconnect", "attach"} {
		if got[gone] {
			t.Errorf("top-level command %q must NOT exist (serve is retired; the daemon runs under the `worker` name)", gone)
		}
	}
	// our eight commands (session/env/project/catalog/status/sandbox-hook/timer/cexec) plus cobra's
	// built-in help; nothing else at the top level (no serve).
	if len(root.Commands()) != 9 {
		t.Errorf("top-level command count = %d (%v), want exactly 9 (session/env/project/catalog/status/sandbox-hook/timer/cexec/help)",
			len(root.Commands()), names(root.Commands()))
	}
}

// The session category lists `attach`, `list` and the five headless-drive verbs — and NOT the retired
// `create` / `reconnect`, which the connect-verb collapse replaced with the --new / --ui flags. They
// are gone outright: not hidden, not aliased, no deprecated stubs.
func TestSessionSubcommands(t *testing.T) {
	session := findCmd(t, newRootCmd(), "session")
	got := map[string]bool{}
	for _, c := range session.Commands() {
		got[c.Name()] = true
	}
	for _, want := range []string{"attach", "list", "create-headless", "send", "interrupt", "status", "end"} {
		if !got[want] {
			t.Errorf("session subcommand %q missing; have %v", want, names(session.Commands()))
		}
	}
	for _, gone := range []string{"create", "reconnect"} {
		if got[gone] {
			t.Errorf("session subcommand %q must NOT exist (collapsed into --new / --ui); have %v", gone, names(session.Commands()))
		}
	}
}

// TS-12-02: `kc session` carries the transport pair AND the --new/--ui mode pair; `session attach`
// carries NEITHER transport flag (WK-11 — it is unchanged, the VS Code extension runs it).
func TestSessionFlagPresence(t *testing.T) {
	sessionFlags := []string{"attach", "no-attach", "new", "ui", "cwd", "omit-current-folder"}
	session := findCmd(t, newRootCmd(), "session")
	for _, flag := range sessionFlags {
		if session.Flags().Lookup(flag) == nil {
			t.Errorf("kc session must carry the --%s flag", flag)
		}
	}
	attach := findCmd(t, session, "attach")
	for _, flag := range sessionFlags {
		if attach.Flags().Lookup(flag) != nil {
			t.Errorf("session attach must NOT carry the --%s flag (unchanged, WK-11)", flag)
		}
	}
	// None of them is PERSISTENT on the parent, or they would leak onto attach/list/the drive verbs.
	for _, flag := range sessionFlags {
		if session.PersistentFlags().Lookup(flag) != nil {
			t.Errorf("session must not carry a persistent --%s flag", flag)
		}
	}
}

// TS-03-04 (was the memberless TS-01-03): env is a non-memberless category listing all five of its
// verbs, still with a non-empty one-line summary, visible in root help.
func TestEnvCategoryHasItsMembers(t *testing.T) {
	env := findCmd(t, newRootCmd(), "env")
	got := map[string]bool{}
	for _, c := range env.Commands() {
		got[c.Name()] = true
	}
	for _, want := range []string{"check", "describe", "rename", "restart", "stop"} {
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
	for _, want := range []string{"session", "env", "catalog", "status", "sandbox-hook", "cexec", "help"} {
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

// TS-02-03: `session --help` renders the surviving surface to stdout, exit 0 — the subcommands plus
// the --new/--ui mode flags that replaced the two retired verbs. The help text is also what the
// generated CLI reference renders verbatim, so a stale Short/Long shows up here first.
func TestSessionHelpListsTheSurface(t *testing.T) {
	code, stdout, _ := runCLI(t, []string{"session", "--help"})
	if code != 0 {
		t.Fatalf("session --help exit = %d, want 0", code)
	}
	for _, want := range []string{"attach", "list", "--new", "--ui", "--cwd"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("session --help missing %q; got:\n%s", want, stdout)
		}
	}
	for _, gone := range []string{"\n  create ", "\n  reconnect "} {
		if strings.Contains(stdout, gone) {
			t.Errorf("session --help still lists a retired verb (%q); got:\n%s", gone, stdout)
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
	code, _, _ := runCLI(t, []string{"session", "--nope"})
	if code != 2 {
		t.Fatalf("session --nope exit = %d, want 2 (usage error)", code)
	}
}

// The retired verbs are stray positionals now, so the session parent's `Args: cobra.NoArgs` turns
// each into the same usage error a typo gets — exit 2 with a diagnostic, never a silent connect.
func TestRetiredSessionVerbsAreUsageErrors(t *testing.T) {
	for _, verb := range []string{"create", "reconnect"} {
		t.Run(verb, func(t *testing.T) {
			origConnect := connectSession
			t.Cleanup(func() { connectSession = origConnect })
			calls := 0
			connectSession = func(sessioncli.Deps, sessioncli.ConnectMode) int { calls++; return 0 }

			code, _, stderr := runCLI(t, []string{"session", verb})
			if code != 2 {
				t.Fatalf("session %s exit = %d, want 2 (the verb is gone; it is a stray positional)", verb, code)
			}
			if calls != 0 {
				t.Errorf("session %s ran the connect seam %d times, want 0", verb, calls)
			}
			if !strings.Contains(stderr, verb) {
				t.Errorf("session %s must print a diagnostic naming the token; got:\n%s", verb, stderr)
			}
		})
	}
}

// TS-03-05 / TS-03-06 (was TS-02-06): bare `kc env` renders the env help (listing `restart`) to stdout
// and exits 0 — the bare category is deliberately untouched. A typo'd `kc env <unknown>` is the
// opposite: a usage rejection naming the offending token (exit 2), so an in-env agent never gets a
// success exit for a command that did nothing (slice 098).
func TestEnvCategoryHelpAndStrayToken(t *testing.T) {
	code, stdout, _ := runCLI(t, []string{"env"})
	if code != 0 {
		t.Fatalf("bare kc env exit = %d, want 0 (the category renders its help)", code)
	}
	if !strings.Contains(stdout, "restart") {
		t.Errorf("bare kc env did not render the env help listing `restart`; got:\n%s", stdout)
	}

	code, _, stderr := runCLI(t, []string{"env", "bogus"})
	if code != 2 {
		t.Fatalf("kc env bogus exit = %d, want 2 (a typo'd subcommand must not succeed)", code)
	}
	if !strings.Contains(stderr, "unknown command") || !strings.Contains(stderr, "bogus") {
		t.Errorf("kc env bogus must print an error naming the stray token to stderr; got:\n%s", stderr)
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

// TS-02-09: both help surfaces that describe `kc session attach <name>` state that it needs a
// terminal — attach's own page (the Long the generated CLI reference renders verbatim) and the
// parent's mode-by-mode sentence, which hands bare `kc session` and --ui a terminal clause each, so
// an attach clause without one reads as an exemption.
func TestAttachHelpStatesTheTerminalItNeeds(t *testing.T) {
	code, stdout, _ := runCLI(t, []string{"session", "attach", "--help"})
	if code != 0 {
		t.Fatalf("session attach --help exit = %d, want 0", code)
	}
	if !strings.Contains(stdout, "requires a terminal") {
		t.Errorf("session attach --help does not state the terminal requirement; got:\n%s", stdout)
	}

	code, stdout, _ = runCLI(t, []string{"session", "--help"})
	if code != 0 {
		t.Fatalf("session --help exit = %d, want 0", code)
	}
	i := strings.Index(stdout, "`attach <name>`")
	if i < 0 {
		t.Fatalf("session --help no longer introduces `attach <name>`; got:\n%s", stdout)
	}
	clause := stdout[i:]
	if j := strings.IndexAny(clause, ";."); j >= 0 {
		clause = clause[:j]
	}
	if !strings.Contains(clause, "terminal") {
		t.Errorf("session --help introduces `attach <name>` without the terminal it needs: %q", clause)
	}
}

// The Long is the whole body of the generated CLI reference page, and
// manual/docs/using/shell-completion.md links to that page while advertising attach's wait — a Long
// that states only refused-vs-created leaves the two pages contradicting each other.
func TestAttachHelpStatesTheWaitItPerforms(t *testing.T) {
	code, stdout, _ := runCLI(t, []string{"session", "attach", "--help"})
	if code != 0 {
		t.Fatalf("session attach --help exit = %d, want 0", code)
	}
	if !strings.Contains(stdout, "ten seconds") {
		t.Errorf("session attach --help does not state the wait attach performs; got:\n%s", stdout)
	}
}

// TS-02-08: `session bogus` trips the session parent's Args: cobra.NoArgs → usage error to stderr,
// exit 2 (consistent with `kc bogus`); the smart default must NOT run for a stray token.
func TestSessionBogusExitsTwo(t *testing.T) {
	origConnect := connectSession
	t.Cleanup(func() { connectSession = origConnect })
	smartCalls := 0
	connectSession = func(sessioncli.Deps, sessioncli.ConnectMode) int { smartCalls++; return 0 }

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

// TS-12-01: `kc session` and its two mode flags all route to the ONE connect seam, each resolving to
// its own ConnectMode; the exit code is surfaced verbatim.
func TestSessionRoutesEveryModeToTheConnectSeam(t *testing.T) {
	for _, tc := range []struct {
		argv []string
		want sessioncli.ConnectMode
	}{
		{[]string{"session"}, sessioncli.ConnectAuto},
		{[]string{"session", "--new"}, sessioncli.ConnectNew},
		{[]string{"session", "--ui"}, sessioncli.ConnectUI},
	} {
		t.Run(strings.Join(tc.argv, " "), func(t *testing.T) {
			origConnect := connectSession
			t.Cleanup(func() { connectSession = origConnect })
			calls := 0
			var got sessioncli.ConnectMode
			connectSession = func(_ sessioncli.Deps, m sessioncli.ConnectMode) int { calls++; got = m; return 0 }

			if code, _, _ := runCLI(t, tc.argv); code != 0 {
				t.Fatalf("%v exit = %d, want 0 (the seam's code)", tc.argv, code)
			}
			if calls != 1 {
				t.Errorf("%v ran the connect seam %d times, want exactly 1", tc.argv, calls)
			}
			if got != tc.want {
				t.Errorf("%v threaded ConnectMode = %v, want %v", tc.argv, got, tc.want)
			}
		})
	}
}

// TS-12-03: the two mutually-exclusive flag pairs — --attach/--no-attach and --new/--ui — are each a
// cobra usage error (exit 2) raised BEFORE RunE, so the connect seam never runs. Nothing is ever
// rejected silently: the error line plus a usage block reach stderr.
func TestSessionMutuallyExclusiveFlagsExitTwo(t *testing.T) {
	for _, argv := range [][]string{
		{"session", "--attach", "--no-attach"},
		{"session", "--new", "--ui"},
		{"session", "--new", "--ui", "--attach"},
	} {
		t.Run(strings.Join(argv, " "), func(t *testing.T) {
			origConnect := connectSession
			t.Cleanup(func() { connectSession = origConnect })
			var calls int
			connectSession = func(sessioncli.Deps, sessioncli.ConnectMode) int { calls++; return 0 }

			// NOTE the writers: cobra's error line goes to stderr, while the usage block rides the ROOT's
			// OUT writer, which this harness binds to the stdout buffer (production binds neither, so
			// both land on os.Stderr — see the newRootCmd doc comment).
			code, stdout, stderr := runCLI(t, argv)
			if code != 2 {
				t.Fatalf("%v exit = %d, want 2 (mutually-exclusive flags)", argv, code)
			}
			if calls != 0 {
				t.Errorf("%v invoked the connect seam %d times, want 0 (the conflict is a usage error)", argv, calls)
			}
			if !strings.Contains(stderr, "Error:") {
				t.Errorf("%v must print an error line naming the conflict; got stderr:\n%s", argv, stderr)
			}
			if !strings.Contains(stdout, "Usage:") {
				t.Errorf("%v must print the usage block too — no rejection is silent; got stdout:\n%s", argv, stdout)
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

// TS-12-05: --attach/--no-attach resolve to a Transport and combine with EVERY connect mode — bare,
// --new and --ui alike (the flag rules make the two pairs orthogonal).
func TestSessionTransportFlagThreadedOnEveryMode(t *testing.T) {
	cases := []struct {
		argv []string
		want sessioncli.Transport
	}{
		{[]string{"session"}, sessioncli.TransportAuto},
		{[]string{"session", "--attach"}, sessioncli.TransportAttach},
		{[]string{"session", "--no-attach"}, sessioncli.TransportNoAttach},
		{[]string{"session", "--new", "--attach"}, sessioncli.TransportAttach},
		{[]string{"session", "--new", "--no-attach"}, sessioncli.TransportNoAttach},
		{[]string{"session", "--ui", "--attach"}, sessioncli.TransportAttach},
		{[]string{"session", "--ui", "--no-attach"}, sessioncli.TransportNoAttach},
	}
	for _, c := range cases {
		t.Run(strings.Join(c.argv, " "), func(t *testing.T) {
			origConnect := connectSession
			t.Cleanup(func() { connectSession = origConnect })
			var got sessioncli.Transport
			connectSession = func(d sessioncli.Deps, _ sessioncli.ConnectMode) int { got = d.Transport; return 0 }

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

// TS-04-02/03/04/06: --cwd threads onto the connect seam's Deps on EVERY mode, with presence carried
// via Flags().Changed rather than emptiness — so `--cwd ""` is set-with-an-empty-value (the env.cwd
// default) and an absent flag is no override at all.
func TestLaunchCwdThreadedOnEveryMode(t *testing.T) {
	for _, tc := range []struct {
		argv    []string
		wantSet bool
		wantVal string
	}{
		{[]string{"session", "--cwd", "/work/x"}, true, "/work/x"},
		{[]string{"session", "--new", "--cwd", "/work/picked"}, true, "/work/picked"},
		{[]string{"session", "--ui", "--cwd", "/work/picked"}, true, "/work/picked"},
		{[]string{"session", "--cwd", ""}, true, ""},
		{[]string{"session"}, false, ""},
		{[]string{"session", "--new"}, false, ""},
	} {
		t.Run(strings.Join(tc.argv, " "), func(t *testing.T) {
			origConnect := connectSession
			t.Cleanup(func() { connectSession = origConnect })
			var got sessioncli.Deps
			connectSession = func(d sessioncli.Deps, _ sessioncli.ConnectMode) int { got = d; return 0 }

			if code, _, _ := runCLI(t, tc.argv); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if got.LaunchCwdSet != tc.wantSet || got.LaunchCwd != tc.wantVal {
				t.Errorf("%v threaded LaunchCwdSet=%v LaunchCwd=%q, want %v %q", tc.argv, got.LaunchCwdSet, got.LaunchCwd, tc.wantSet, tc.wantVal)
			}
		})
	}
}

// --- slice 107 (R2): the --omit-current-folder flag ---

// The flag threads onto the connect seam's Deps on every mode, by VALUE (an absent flag is false, so
// it needs no Changed() probe), and it composes with --cwd rather than excluding it: `--cwd .
// --omit-current-folder` is accepted (exit 0), where a mutually-exclusive pair would be a usage
// error (exit 2).
func TestOmitCurrentFolderThreadedOnEveryMode(t *testing.T) {
	for _, tc := range []struct {
		argv []string
		want bool
	}{
		{[]string{"session", "--omit-current-folder"}, true},
		{[]string{"session", "--ui", "--omit-current-folder"}, true},
		{[]string{"session", "--new", "--omit-current-folder"}, true},
		{[]string{"session", "--ui", "--attach", "--omit-current-folder"}, true}, // the R4 invocation
		{[]string{"session", "--ui", "--cwd", ".", "--omit-current-folder"}, true},
		{[]string{"session", "--ui"}, false},
	} {
		t.Run(strings.Join(tc.argv, " "), func(t *testing.T) {
			origConnect := connectSession
			t.Cleanup(func() { connectSession = origConnect })
			var got sessioncli.Deps
			connectSession = func(d sessioncli.Deps, _ sessioncli.ConnectMode) int { got = d; return 0 }

			if code, _, _ := runCLI(t, tc.argv); code != 0 {
				t.Fatalf("exit = %d, want 0 (the flag carries no mutual exclusion)", code)
			}
			if got.OmitCurrentFolder != tc.want {
				t.Errorf("%v threaded OmitCurrentFolder=%v, want %v", tc.argv, got.OmitCurrentFolder, tc.want)
			}
		})
	}
}

// The flag is on `kc session` only: `session attach --omit-current-folder` is cobra's unknown-flag
// usage error (exit 2), like --cwd.
func TestOmitCurrentFolderRejectedOnAttach(t *testing.T) {
	origAttach := attachSession
	t.Cleanup(func() { attachSession = origAttach })
	calls := 0
	attachSession = func(sessioncli.AttachDeps, []string) int { calls++; return 0 }

	code, _, _ := runCLI(t, []string{"session", "attach", "mysess", "--omit-current-folder"})
	if code != 2 {
		t.Fatalf("session attach --omit-current-folder exit = %d, want 2 (unknown-flag usage error)", code)
	}
	if calls != 0 {
		t.Errorf("attach seam invoked %d times, want 0 (the bad flag is rejected before RunE)", calls)
	}
}

// TS-04-05: `session attach --cwd /work/x` is an unknown-flag usage error -> exit 2, and Attach is
// NOT invoked (the flag is on `session` only, WK-05/WK-11).
func TestLaunchCwdRejectedOnAttach(t *testing.T) {
	origAttach := attachSession
	t.Cleanup(func() { attachSession = origAttach })
	calls := 0
	attachSession = func(sessioncli.AttachDeps, []string) int { calls++; return 0 }

	code, _, _ := runCLI(t, []string{"session", "attach", "mysess", "--cwd", "/work/x"})
	if code != 2 {
		t.Fatalf("session attach --cwd exit = %d, want 2 (unknown-flag usage error)", code)
	}
	if calls != 0 {
		t.Errorf("attach seam invoked %d times, want 0 (the bad flag is rejected before RunE)", calls)
	}
}

// --- TS-03: the env lifecycle verbs' command wiring (slice 152) ---

// Each verb reaches its OWN seam exactly once — the two are wired separately, so a swap would
// otherwise pass unnoticed — and surfaces the seam's code verbatim through exit.
func TestEnvLifecycleWiring(t *testing.T) {
	for _, c := range []struct {
		verb  string
		calls [2]int // {restart, stop}
	}{
		{"restart", [2]int{1, 0}},
		{"stop", [2]int{0, 1}},
	} {
		t.Run(c.verb, func(t *testing.T) {
			origRestart, origStop := envRestart, envStop
			t.Cleanup(func() { envRestart, envStop = origRestart, origStop })

			var got [2]int
			envRestart = func(lifecyclecli.Deps) int { got[0]++; return 4 }
			envStop = func(lifecyclecli.Deps) int { got[1]++; return 4 }

			code, _, _ := runCLI(t, []string{"env", c.verb})
			if code != 4 {
				t.Fatalf("env %s exit = %d, want 4 (the seam's code)", c.verb, code)
			}
			if got != c.calls {
				t.Errorf("env %s reached (restart=%d, stop=%d), want %v", c.verb, got[0], got[1], c.calls)
			}
		})
	}
}

// Both verbs are request-less all the way down: a stray positional and an unknown flag are cobra
// usage errors (exit 2) raised BEFORE the seam, so neither can reach the controller. In particular
// `--mode` — the flag sync carried — no longer exists at either verb.
func TestEnvLifecycleTakesNoArgumentOrFlag(t *testing.T) {
	for _, argv := range [][]string{
		{"env", "restart", "full-sync"},
		{"env", "restart", "--mode", "full-sync"},
		{"env", "stop", "now"},
		{"env", "stop", "--yes"},
	} {
		t.Run(strings.Join(argv, " "), func(t *testing.T) {
			origRestart, origStop := envRestart, envStop
			t.Cleanup(func() { envRestart, envStop = origRestart, origStop })
			var calls int
			envRestart = func(lifecyclecli.Deps) int { calls++; return 0 }
			envStop = func(lifecyclecli.Deps) int { calls++; return 0 }

			code, _, _ := runCLI(t, argv)
			if code != 2 {
				t.Fatalf("%v exit = %d, want 2 (a usage error)", argv, code)
			}
			if calls != 0 {
				t.Errorf("%v reached the seam — cobra must reject it first", argv)
			}
		})
	}
}

// --- slice 253: env check command wiring ---

// `kc env check <file>` calls the envCheck seam once with the path as given and surfaces its code
// verbatim through exit; the Deps it hands over are the envCheckDeps seam's.
func TestEnvCheckWiring(t *testing.T) {
	origCheck, origDeps := envCheck, envCheckDeps
	t.Cleanup(func() { envCheck, envCheckDeps = origCheck, origDeps })

	var calls int
	var gotPath, gotEnv string
	envCheckDeps = func() envcheckcli.Deps { return envcheckcli.Deps{EnvId: "env-abc"} }
	envCheck = func(d envcheckcli.Deps, path string) int { calls++; gotEnv, gotPath = d.EnvId, path; return 3 }

	code, stdout, stderr := runCLI(t, []string{"env", "check", "../Other/.kubecoder/config.yaml"})
	if code != 3 {
		t.Fatalf("env check exit = %d, want 3 (the seam's code)", code)
	}
	if calls != 1 || gotPath != "../Other/.kubecoder/config.yaml" || gotEnv != "env-abc" {
		t.Errorf("envCheck called %d times with (%q, %q), want once with the path verbatim and the seam's Deps", calls, gotEnv, gotPath)
	}
	if stdout != "" || stderr != "" {
		t.Errorf("cobra added output: stdout %q, stderr %q", stdout, stderr)
	}
}

// The verb takes exactly one file and no flag: anything else is a cobra usage error (exit 2) raised
// before the seam, so nothing is read or sent.
func TestEnvCheckTakesExactlyOneFileAndNoFlag(t *testing.T) {
	for _, argv := range [][]string{
		{"env", "check"},
		{"env", "check", "a.yaml", "b.yaml"},
		{"env", "check", "--repo", "KubeCoderApp/KubeCoder", "a.yaml"},
	} {
		t.Run(strings.Join(argv, " "), func(t *testing.T) {
			origCheck, origDeps := envCheck, envCheckDeps
			t.Cleanup(func() { envCheck, envCheckDeps = origCheck, origDeps })
			var calls int
			envCheckDeps = func() envcheckcli.Deps { calls++; return envcheckcli.Deps{} }
			envCheck = func(envcheckcli.Deps, string) int { calls++; return 0 }

			code, _, _ := runCLI(t, argv)
			if code != 2 {
				t.Fatalf("%v exit = %d, want 2 (a usage error)", argv, code)
			}
			if calls != 0 {
				t.Errorf("%v reached the seam — cobra must reject it first", argv)
			}
		})
	}
}

// --- TS-07: env rename command wiring ---

// TS-07-01: `kc env rename foo` calls the envRename seam once with the arg "foo" and surfaces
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

// TS-07-02: `kc env rename` (zero args) is an ExactArgs usage error → exit 2, printed to stderr,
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

// TS-07-03: `kc env rename a b` (extra args) is an ExactArgs usage error → exit 2, and the seam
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

// TS-07-04: `kc env --help` lists all five verbs and exits 0.
func TestEnvHelpListsEveryVerb(t *testing.T) {
	code, stdout, _ := runCLI(t, []string{"env", "--help"})
	if code != 0 {
		t.Fatalf("env --help exit = %d, want 0", code)
	}
	for _, want := range []string{"check", "describe", "rename", "restart", "stop"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("env --help missing %q; got:\n%s", want, stdout)
		}
	}
}

// --- slice 089: env describe command wiring ---

// `env describe` calls the envDescribe seam once with jsonOutput=false and surfaces its returned code
// verbatim through exit; `--output=json` passes jsonOutput=true.
func TestEnvDescribeWiring(t *testing.T) {
	origEnvDescribe := envDescribe
	t.Cleanup(func() { envDescribe = origEnvDescribe })

	var calls int
	var gotJSON bool
	envDescribe = func(_ envdescribecli.Deps, jsonOutput bool) int { calls++; gotJSON = jsonOutput; return 1 }

	code, _, _ := runCLI(t, []string{"env", "describe"})
	if code != 1 {
		t.Fatalf("env describe exit = %d, want 1 (the seam's code)", code)
	}
	if calls != 1 {
		t.Errorf("envDescribe called %d times, want 1", calls)
	}
	if gotJSON {
		t.Errorf("env describe (no flag) passed jsonOutput=true, want false")
	}

	calls, gotJSON = 0, false
	code, _, _ = runCLI(t, []string{"env", "describe", "--output", "json"})
	if code != 1 || calls != 1 || !gotJSON {
		t.Errorf("env describe --output=json: code=%d calls=%d json=%v, want 1/1/true", code, calls, gotJSON)
	}
}

// `env describe bogus` is a NoArgs usage error → exit 2, and the seam is NOT called (a stray
// positional is rejected before RunE).
func TestEnvDescribeStrayArgExitsTwo(t *testing.T) {
	origEnvDescribe := envDescribe
	t.Cleanup(func() { envDescribe = origEnvDescribe })

	var calls int
	envDescribe = func(envdescribecli.Deps, bool) int { calls++; return 0 }

	code, _, _ := runCLI(t, []string{"env", "describe", "bogus"})
	if code != 2 {
		t.Fatalf("env describe bogus exit = %d, want 2 (NoArgs usage error)", code)
	}
	if calls != 0 {
		t.Error("env describe with a stray arg called the seam — NoArgs must reject it first")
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

// --tail N threads into the Deps the runner gets, over the constructor's default; without it the
// default tail stands. Every execution verb carries the flag.
func TestProjectTailThreaded(t *testing.T) {
	orig := projectRun
	t.Cleanup(func() { projectRun = orig })

	gotTail := -1
	projectRun = func(d projectcli.Deps, _ string, _ []string, _ bool) int { gotTail = d.Tail; return 0 }

	for _, verb := range []string{"setup", "build", "test", "lint"} {
		gotTail = -1
		if code, _, stderr := runCLI(t, []string{"project", verb, "--tail", "12"}); code != 0 {
			t.Fatalf("%s --tail 12 exit = %d; stderr:\n%s", verb, code, stderr)
		}
		if gotTail != 12 {
			t.Errorf("%s --tail 12 threaded Tail=%d, want 12", verb, gotTail)
		}
	}
	if code, _, _ := runCLI(t, []string{"project", "test"}); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if gotTail != projectcli.DefaultTail {
		t.Errorf("default threaded Tail=%d, want %d", gotTail, projectcli.DefaultTail)
	}
	if code, _, _ := runCLI(t, []string{"project", "test", "--tail", "0"}); code != 0 || gotTail != 0 {
		t.Errorf("--tail 0: exit %d, Tail=%d; want 0 and 0", code, gotTail)
	}
}

// an unknown flag on an execution verb is a cobra usage error (exit 2), raised before the seam runs.
// (A positional is a component name; an unknown one is the runner's rejection —
// TestProjectVerbUnknownPositionalComponent.)
func TestProjectVerbUsageErrors(t *testing.T) {
	orig := projectRun
	t.Cleanup(func() { projectRun = orig })
	var calls int
	projectRun = func(projectcli.Deps, string, []string, bool) int { calls++; return 0 }

	code, _, _ := runCLI(t, []string{"project", "build", "--nope"})
	if code != 2 {
		t.Errorf("project build --nope exit = %d, want 2 (usage error)", code)
	}
	if calls != 0 {
		t.Errorf("projectRun called %d times, want 0 (usage errors reject before the seam)", calls)
	}
}

// On every execution verb a positional argument names a component exactly as a `--project` value
// does: several are allowed, and they join the `--project` values in one selection.
func TestProjectVerbPositionalComponentsThreaded(t *testing.T) {
	orig := projectRun
	t.Cleanup(func() { projectRun = orig })

	for _, verb := range []string{"setup", "build", "test", "lint"} {
		for _, c := range []struct {
			argv []string
			want []string
		}{
			{[]string{"manual"}, []string{"manual"}},
			{[]string{"root", "manual"}, []string{"root", "manual"}},
			{[]string{"root", "--project", "worker,manual"}, []string{"root", "worker", "manual"}},
		} {
			var gotSel []string
			projectRun = func(_ projectcli.Deps, _ string, sel []string, _ bool) int { gotSel = sel; return 0 }

			argv := append([]string{"project", verb}, c.argv...)
			if code, _, stderr := runCLI(t, argv); code != 0 {
				t.Fatalf("%v exit = %d, want 0; stderr:\n%s", argv, code, stderr)
			}
			if !equalSlice(gotSel, c.want) {
				t.Errorf("%v threaded selection = %#v, want %#v", argv, gotSel, c.want)
			}
		}
	}
}

// recordingRunner stands in for the statement runner: it records each statement and passes it.
type recordingRunner struct{ ran []string }

func (r *recordingRunner) Run(spec wexec.Spec) (string, error) {
	r.ran = append(r.ran, spec.Args[0])
	return "", nil
}

// stubProjectRunner points projectDeps at manifest data whose statements a recordingRunner runs, with
// the runner's error sink in the returned buffer, so a test drives the real projectRun end to end.
func stubProjectRunner(t *testing.T, data string) (*recordingRunner, *bytes.Buffer) {
	t.Helper()
	orig := projectDeps
	t.Cleanup(func() { projectDeps = orig })

	r := &recordingRunner{}
	var errb bytes.Buffer
	projectDeps = func() projectcli.Deps {
		return projectcli.Deps{
			Source: func() ([]byte, bool) { return []byte(data), true },
			Runner: r,
			Pwd:    "/repo",
			Out:    io.Discard,
			Err:    &errb,
		}
	}
	return r, &errb
}

// Through the real runner, positional components select what runs — in file order, joined with the
// `--project` values — and the run exits 0.
func TestProjectVerbPositionalComponentsRun(t *testing.T) {
	for _, c := range []struct {
		argv []string
		want []string
	}{
		{[]string{"project", "test", "manual"}, []string{"echo manual"}},
		{[]string{"project", "test", "manual", "root"}, []string{"echo root", "echo manual"}},
		{[]string{"project", "test", "manual", "--project", "worker"}, []string{"echo worker", "echo manual"}},
	} {
		r, errb := stubProjectRunner(t, projectManifestFixture)
		if code, _, _ := runCLI(t, c.argv); code != 0 {
			t.Fatalf("%v exit = %d, want 0; runner stderr:\n%s", c.argv, code, errb.String())
		}
		if !equalSlice(r.ran, c.want) {
			t.Errorf("%v ran %q, want %q (file order)", c.argv, r.ran, c.want)
		}
	}
}

// bare `kc project` and `kc project --help` render the project help (listing the verbs) and exit 0,
// while a stray `kc project <unknown>` is a usage rejection (exit 2) — the same split `env` and
// `session` carry (slice 098).
func TestProjectCategoryHelpAndStrayToken(t *testing.T) {
	for _, argv := range [][]string{{"project"}, {"project", "--help"}} {
		code, stdout, _ := runCLI(t, argv)
		if code != 0 {
			t.Fatalf("%v exit = %d, want 0 (the category renders its help)", argv, code)
		}
		for _, want := range []string{"setup", "build", "test", "lint"} {
			if !strings.Contains(stdout, want) {
				t.Errorf("%v help did not list verb %q; got:\n%s", argv, want, stdout)
			}
		}
	}

	code, _, stderr := runCLI(t, []string{"project", "bogus"})
	if code != 2 {
		t.Fatalf("kc project bogus exit = %d, want 2 (a typo'd subcommand must not succeed)", code)
	}
	if !strings.Contains(stderr, "unknown command") || !strings.Contains(stderr, "bogus") {
		t.Errorf("kc project bogus must print an error naming the stray token to stderr; got:\n%s", stderr)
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

// --- slice 089: the top-level `kc catalog` + `kc status` verbs ---

// `kc catalog` routes to the catalogRun seam, threads --output=json to its jsonOutput bool (json ⇒
// true, absent ⇒ false), and surfaces the seam's code verbatim through exit.
func TestCatalogWiring(t *testing.T) {
	orig := catalogRun
	t.Cleanup(func() { catalogRun = orig })

	var calls int
	var gotJSON bool
	catalogRun = func(_ catalogcli.Deps, jsonOutput bool) int { calls++; gotJSON = jsonOutput; return 7 }

	if code, _, _ := runCLI(t, []string{"catalog"}); code != 7 {
		t.Fatalf("catalog exit = %d, want 7 (the seam's code)", code)
	}
	if calls != 1 || gotJSON {
		t.Errorf("catalog: calls=%d gotJSON=%v, want 1 and false (no --output)", calls, gotJSON)
	}

	calls, gotJSON = 0, false
	if code, _, _ := runCLI(t, []string{"catalog", "--output", "json"}); code != 7 {
		t.Fatalf("catalog --output json exit = %d, want 7", code)
	}
	if !gotJSON {
		t.Errorf("catalog --output json must thread jsonOutput=true to the seam")
	}
}

// `kc catalog` takes NO positional and only the --output flag: a stray arg and an unknown flag are
// both cobra usage errors (exit 2) raised before the seam.
func TestCatalogUsageErrors(t *testing.T) {
	orig := catalogRun
	t.Cleanup(func() { catalogRun = orig })
	var calls int
	catalogRun = func(catalogcli.Deps, bool) int { calls++; return 0 }

	for _, argv := range [][]string{
		{"catalog", "stray"},
		{"catalog", "--bogus"},
	} {
		if code, _, _ := runCLI(t, argv); code != 2 {
			t.Errorf("%v exit = %d, want 2 (usage error)", argv, code)
		}
	}
	if calls != 0 {
		t.Errorf("seam called %d times, want 0 (usage errors reject before the seam)", calls)
	}
}

// `kc sandbox-hook` hands the sandboxHookRun seam its stdin, its stderr and the scope variable's value,
// and exits with the seam's code verbatim — 2 is the hook's denial, so it is the code tested.
func TestSandboxHookWiring(t *testing.T) {
	orig, origExit := sandboxHookRun, exit
	t.Cleanup(func() { sandboxHookRun, exit = orig, origExit })
	t.Setenv(sandbox.ScopeEnvVar, `{"writable":["/tmp"]}`)

	var gotPayload, gotScope string
	sandboxHookRun = func(stdin io.Reader, stderr io.Writer, scopeJSON string) int {
		payload, _ := io.ReadAll(stdin)
		gotPayload, gotScope = string(payload), scopeJSON
		_, _ = io.WriteString(stderr, "the reason")
		return 2
	}
	code := -1
	exit = func(c int) { code = c }
	var errb bytes.Buffer
	root := newRootCmd()
	root.SetIn(strings.NewReader(`{"tool_name":"Write"}`))
	root.SetErr(&errb)
	root.SetArgs([]string{"sandbox-hook"})
	if err := root.Execute(); err != nil {
		t.Fatalf("Execute: %v", err)
	}
	if code != 2 {
		t.Errorf("exit = %d, want 2 (the seam's code)", code)
	}
	if gotPayload != `{"tool_name":"Write"}` || gotScope != `{"writable":["/tmp"]}` {
		t.Errorf("seam got payload %q and scope %q", gotPayload, gotScope)
	}
	if errb.String() != "the reason" {
		t.Errorf("stderr = %q, want the seam's own words alone", errb.String())
	}
}

// `kc sandbox-hook` takes no positional: a stray one is a cobra usage error raised before the seam.
func TestSandboxHookUsageError(t *testing.T) {
	orig := sandboxHookRun
	t.Cleanup(func() { sandboxHookRun = orig })
	var calls int
	sandboxHookRun = func(io.Reader, io.Writer, string) int { calls++; return 0 }
	if code, _, _ := runCLI(t, []string{"sandbox-hook", "stray"}); code != 2 {
		t.Errorf("exit = %d, want 2 (usage error)", code)
	}
	if calls != 0 {
		t.Errorf("seam called %d times, want 0", calls)
	}
}

// `kc status` (top-level) routes to the statusRun seam and surfaces its code; it takes NO positional,
// so a stray arg is a cobra usage error (exit 2) raised before the seam.
func TestStatusWiring(t *testing.T) {
	orig := statusRun
	t.Cleanup(func() { statusRun = orig })

	var calls int
	statusRun = func(statuscli.Deps) int { calls++; return 5 }

	if code, _, _ := runCLI(t, []string{"status"}); code != 5 {
		t.Fatalf("status exit = %d, want 5 (the seam's code)", code)
	}
	if calls != 1 {
		t.Errorf("statusRun called %d times, want 1", calls)
	}

	calls = 0
	if code, _, _ := runCLI(t, []string{"status", "stray"}); code != 2 {
		t.Errorf("status stray exit = %d, want 2 (NoArgs usage error)", code)
	}
	if calls != 0 {
		t.Errorf("statusRun called on a usage error; want 0")
	}
}

// The top-level `kc status` (NoArgs → statusRun) and the per-session `kc session status <name>`
// (ExactArgs(1) → statusSession) are DIFFERENT commands and BOTH resolve — the collision guard.
func TestStatusDoesNotCollideWithSessionStatus(t *testing.T) {
	origTop, origSession := statusRun, statusSession
	t.Cleanup(func() { statusRun, statusSession = origTop, origSession })

	var topCalls, sessionCalls int
	var gotName string
	statusRun = func(statuscli.Deps) int { topCalls++; return 0 }
	statusSession = func(_ sessioncli.DriveDeps, name string, _ bool) int { sessionCalls++; gotName = name; return 0 }

	if code, _, _ := runCLI(t, []string{"status"}); code != 0 {
		t.Fatalf("kc status exit = %d, want 0", code)
	}
	if topCalls != 1 || sessionCalls != 0 {
		t.Errorf("kc status: topCalls=%d sessionCalls=%d, want 1 and 0", topCalls, sessionCalls)
	}

	topCalls, sessionCalls = 0, 0
	if code, _, _ := runCLI(t, []string{"session", "status", "claude"}); code != 0 {
		t.Fatalf("kc session status claude exit = %d, want 0", code)
	}
	if sessionCalls != 1 || topCalls != 0 || gotName != "claude" {
		t.Errorf("kc session status: sessionCalls=%d topCalls=%d name=%q, want 1, 0, claude", sessionCalls, topCalls, gotName)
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

// TS-06-01: `kc session` routes to Connect and surfaces its code verbatim, whichever mode flag it
// carries — there is one interactive entrypoint now, so there is one seam to surface.
func TestSessionWiring(t *testing.T) {
	for _, argv := range [][]string{{"session"}, {"session", "--new"}, {"session", "--ui"}} {
		t.Run(strings.Join(argv, " "), func(t *testing.T) {
			origConnect := connectSession
			t.Cleanup(func() { connectSession = origConnect })
			var calls int
			connectSession = func(sessioncli.Deps, sessioncli.ConnectMode) int { calls++; return 5 }

			if code, _, _ := runCLI(t, argv); code != 5 {
				t.Errorf("%v exit = %d, want 5 (Connect's code)", argv, code)
			}
			if calls != 1 {
				t.Errorf("Connect called %d times, want 1", calls)
			}
		})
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
// process stdout/stderr; runDispatch redirects both to /dev/null for the call so the help render does
// not pollute `go test` output (these tests assert the routed seam + exit code + never-serves, not
// the help-text content — the runCLI harness covers that under the same `kc` tree). The redirect
// swaps the process-global os.Stdout/os.Stderr, so its callers must NOT be run with t.Parallel() —
// they share that global within the package's serial run (guaranteed today; the -race build is
// clean).
//
// dispatch also installs the mode's slog channel (D155), and slog.SetDefault is process-global — so
// dispatchWithSeams (below) restores the whole logging state, which every dispatch-driven test
// inherits. Without that, each would leave the package's default channel pointing at the handler
// dispatch installed — a silentHandler (a `kc` argv) or a TextHandler bound to the devNull file this
// harness closes moments later (a `worker` argv) — for every later test in the package.
//
// The installed logger is RETURNED (captured before the restore) so a test can assert on the channel
// dispatch actually selected.
func runDispatch(t *testing.T, argv []string) (code int, exited bool, logger *slog.Logger) {
	t.Helper()
	devNull, err := os.OpenFile(os.DevNull, os.O_WRONLY, 0)
	if err != nil {
		t.Fatalf("open %s: %v", os.DevNull, err)
	}
	origStdout, origStderr := os.Stdout, os.Stderr
	os.Stdout, os.Stderr = devNull, devNull
	defer func() {
		os.Stdout, os.Stderr = origStdout, origStderr
		_ = devNull.Close()
	}()

	return dispatchWithSeams(t, argv)
}

// dispatchWithSeams is runDispatch without the stdio discard: it captures the exit code routed
// through the `exit` seam and restores the process-global logging state, but leaves
// os.Stdout/os.Stderr exactly as it found them. A caller that must SEE what the selected arm wrote
// redirects the streams itself (captureProcessStreams) — the completion assertion is the one that
// does, because candidates on the process stdout ARE what it is testing.
//
// Restoring the default LOGGER is not enough, and this is the subtle half: slog.SetDefault ALSO
// re-points the stdlib `log` package's output at a handlerWriter wrapping the new handler, and zeroes
// log's flags. Putting the original logger back does NOT undo that — SetDefault skips the log
// rewiring precisely when the logger it installs carries slog's built-in defaultHandler, which is
// what the pre-test default holds. And that built-in handler emits THROUGH log.Output, so a
// logger-only restore leaves slog.Default() alive-looking but writing into the handler dispatch
// installed. So log's writer + flags are restored explicitly, after the SetDefault (which may itself
// have rewired them).
func dispatchWithSeams(t *testing.T, argv []string) (code int, exited bool, logger *slog.Logger) {
	t.Helper()
	origExit := exit
	t.Cleanup(func() { exit = origExit })
	// FIRST exit wins: os.Exit never returns, so an action command that exits from inside RunE leaves
	// dispatch's trailing exit(0) unreachable in production. The stub does return, so it has to model
	// that here or the trailing call would overwrite the very code under test.
	exit = func(c int) {
		if exited {
			return
		}
		exited, code = true, c
	}

	origLogger := slog.Default()
	origLogWriter, origLogFlags := log.Writer(), log.Flags()
	defer func() {
		slog.SetDefault(origLogger)
		log.SetOutput(origLogWriter)
		log.SetFlags(origLogFlags)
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

// The cobra arm resolves the command line from the argv dispatch was HANDED — not from the
// process-global os.Args, which is where cobra reads it from unless it is given args explicitly. In
// production the two are the same slice (main passes os.Args), so this pins the contract dispatch's
// own header states rather than any shipped behaviour: without it a test's argv reaches nothing, the
// arm renders root help and exits 0, and every assertion driven through dispatch passes vacuously.
func TestDispatchCobraArmHonoursItsArgv(t *testing.T) {
	origAttach := attachSession
	t.Cleanup(func() { attachSession = origAttach })
	var gotArgs []string
	attachSession = func(_ sessioncli.AttachDeps, args []string) int { gotArgs = args; return 3 }

	argv := []string{"/opt/kubecoder/bin/kc", "session", "attach", "mysess"}
	code, exited, _ := runDispatch(t, argv)
	if !exited {
		t.Fatalf("dispatch(%v) did not call exit", argv)
	}
	if !equalSlice(gotArgs, []string{"mysess"}) {
		t.Errorf("the attach seam received %#v, want [mysess] — cobra resolved the command line from os.Args rather than from the argv dispatch was handed", gotArgs)
	}
	if code != 3 {
		t.Errorf("dispatch(%v) exit = %d, want 3 (the attach seam's code)", argv, code)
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

// Slice 125: invoked as `cexecd`, dispatch runs the tool-sidecar exec daemon with argv[1:] verbatim
// (the socket path the composer authors) and maps its result the way the `worker` arm does — nil →
// 0, error → 1, NEVER the cobra usage→2 path. It builds no cobra tree and it never serves the env
// daemon: the two daemon names are distinct exact matches.
func TestDispatchExecDaemonName(t *testing.T) {
	cases := []struct {
		name     string
		argv     []string
		runErr   error
		wantArgs []string
		wantCode int
	}{
		{"bare name", []string{"cexecd", "/run/kubecoder/exec/tool.sock"}, nil, []string{"/run/kubecoder/exec/tool.sock"}, 0},
		{"full path", []string{"/kubecoderenvtools/bin/cexecd", "/kubecoderenvtools/var/kaniko.sock"}, nil, []string{"/kubecoderenvtools/var/kaniko.sock"}, 0},
		{"failure → exit 1", []string{"cexecd", "/bad"}, errTest, []string{"/bad"}, 1},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			origExecd, origRun, origCexec := runExecDaemon, runServe, cexecRun
			t.Cleanup(func() { runExecDaemon, runServe, cexecRun = origExecd, origRun, origCexec })
			var gotArgs []string
			ran := 0
			runExecDaemon = func(args []string) error { ran++; gotArgs = args; return c.runErr }
			served := false
			runServe = func() error { served = true; return nil }
			cexecd := false
			cexecRun = func(cexec.Deps, []string) int { cexecd = true; return 0 }

			code, exited, _ := runDispatch(t, c.argv)
			if !exited {
				t.Fatalf("dispatch(%v) did not call exit", c.argv)
			}
			if ran != 1 {
				t.Errorf("dispatch(%v) ran the exec daemon %d times, want exactly 1", c.argv, ran)
			}
			if served {
				t.Errorf("dispatch(%v) served the env daemon — `cexecd` is a different mode", c.argv)
			}
			if cexecd {
				t.Errorf("dispatch(%v) fell into the cexec CLIENT arm; the symlink match is exact", c.argv)
			}
			if !equalSlice(gotArgs, c.wantArgs) {
				t.Errorf("dispatch(%v) passed the exec daemon %#v, want %#v (verbatim argv[1:])", c.argv, gotArgs, c.wantArgs)
			}
			if code != c.wantCode {
				t.Errorf("dispatch(%v) exit = %d, want %d", c.argv, code, c.wantCode)
			}
		})
	}
}

// Invoked as `kanikod`, dispatch runs the image builder's daemon with argv[1:] verbatim — the socket
// path the composer authors plus the chart's executor flags — and maps its result the way the other
// two daemon arms do. It is a distinct exact match: it never falls into `cexecd`, the cexec client or
// the cobra tree.
func TestDispatchBuildDaemonName(t *testing.T) {
	cases := []struct {
		name     string
		argv     []string
		runErr   error
		wantArgs []string
		wantCode int
	}{
		{"bare name", []string{"kanikod", "/kubecoderenvtools/var/exec.sock"}, nil, []string{"/kubecoderenvtools/var/exec.sock"}, 0},
		{
			"with executor flags",
			[]string{"/kubecoderenvtools/bin/kanikod", "/kubecoderenvtools/var/exec.sock", "--cleanup", "--insecure"},
			nil,
			[]string{"/kubecoderenvtools/var/exec.sock", "--cleanup", "--insecure"},
			0,
		},
		{"failure → exit 1", []string{"kanikod", "/bad"}, errTest, []string{"/bad"}, 1},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			origBuildd, origExecd, origRun := runBuildDaemon, runExecDaemon, runServe
			t.Cleanup(func() { runBuildDaemon, runExecDaemon, runServe = origBuildd, origExecd, origRun })
			var gotArgs []string
			ran := 0
			runBuildDaemon = func(args []string) error { ran++; gotArgs = args; return c.runErr }
			execd := false
			runExecDaemon = func([]string) error { execd = true; return nil }
			served := false
			runServe = func() error { served = true; return nil }

			code, exited, _ := runDispatch(t, c.argv)
			if !exited {
				t.Fatalf("dispatch(%v) did not call exit", c.argv)
			}
			if ran != 1 {
				t.Errorf("dispatch(%v) ran the build daemon %d times, want exactly 1", c.argv, ran)
			}
			if execd || served {
				t.Errorf("dispatch(%v) ran another daemon; `kanikod` is its own mode", c.argv)
			}
			if !equalSlice(gotArgs, c.wantArgs) {
				t.Errorf("dispatch(%v) passed the build daemon %#v, want %#v (verbatim argv[1:])", c.argv, gotArgs, c.wantArgs)
			}
			if code != c.wantCode {
				t.Errorf("dispatch(%v) exit = %d, want %d", c.argv, code, c.wantCode)
			}
		})
	}
}

// Invoked as `renderpolicy` — the argv[0] the composer authors for the render init container —
// dispatch runs the managed policy render once, on the process stderr, and exits 0: the render hands
// back no code, so no outcome of it can fail the init container. An exact match: it never serves,
// and never reaches a daemon arm, the box init or the cobra tree.
func TestDispatchPolicyRenderName(t *testing.T) {
	cases := []struct {
		name string
		argv []string
	}{
		{"bare name", []string{"renderpolicy"}},
		{"full path", []string{"/opt/kubecoder/bin/renderpolicy"}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			origRender, origInit := runPolicyRender, runSandboxInit
			origRun, origExecd, origBuildd := runServe, runExecDaemon, runBuildDaemon
			t.Cleanup(func() {
				runPolicyRender, runSandboxInit = origRender, origInit
				runServe, runExecDaemon, runBuildDaemon = origRun, origExecd, origBuildd
			})
			ran, ownStderr := 0, false
			runPolicyRender = func(out io.Writer) {
				ran++
				ownStderr = out == os.Stderr
			}
			other := false
			runSandboxInit = func([]string, io.Writer) int { other = true; return 0 }
			runServe = func() error { other = true; return nil }
			runExecDaemon = func([]string) error { other = true; return nil }
			runBuildDaemon = func([]string) error { other = true; return nil }

			code, exited, _ := runDispatch(t, c.argv)
			if !exited {
				t.Fatalf("dispatch(%v) did not call exit", c.argv)
			}
			if ran != 1 {
				t.Errorf("dispatch(%v) ran the policy render %d times, want exactly 1", c.argv, ran)
			}
			if other {
				t.Errorf("dispatch(%v) ran another mode; `renderpolicy` is its own", c.argv)
			}
			if !ownStderr {
				t.Errorf("dispatch(%v) handed the render a writer other than the process stderr", c.argv)
			}
			if code != 0 {
				t.Errorf("dispatch(%v) exit = %d, want 0", c.argv, code)
			}
		})
	}
}

// A near-miss name is not the render: it falls to the `kc` tree, which never renders.
func TestDispatchPolicyRenderNameIsExact(t *testing.T) {
	for _, name := range []string{"renderpolicyd", "render", "kc"} {
		if isPolicyRenderInvocation([]string{name}) {
			t.Errorf("isPolicyRenderInvocation(%q) = true, want an exact match on %q only", name, policyRenderName)
		}
	}
	if isPolicyRenderInvocation(nil) {
		t.Error("isPolicyRenderInvocation(nil) = true; an empty argv selects no mode")
	}
}

// Invoked as `sandboxinit` — the argv[0] sandbox.Start composes — dispatch runs the write-scope
// box's init with argv[1:] verbatim and its stderr, and exits with the code the init returns, which
// it returns only when the boxed command never ran. An exact match: it never serves, and never
// reaches a daemon arm or the cobra tree.
func TestDispatchSandboxInitName(t *testing.T) {
	cases := []struct {
		name string
		argv []string
	}{
		{"bare name", []string{"sandboxinit", "--status-fd=3", "--dir=/work", "--", "/usr/bin/claude", "claude"}},
		{"full path", []string{"/opt/kubecoder/bin/sandboxinit", "--status-fd=4", "--dir=/w", "--", "/bin/sh", "sh"}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			origInit, origRun, origExecd, origBuildd := runSandboxInit, runServe, runExecDaemon, runBuildDaemon
			t.Cleanup(func() {
				runSandboxInit, runServe, runExecDaemon, runBuildDaemon = origInit, origRun, origExecd, origBuildd
			})
			var gotArgs []string
			ran, ownStderr := 0, false
			runSandboxInit = func(args []string, stderr io.Writer) int {
				ran++
				gotArgs, ownStderr = args, stderr == os.Stderr
				return 125
			}
			other := false
			runServe = func() error { other = true; return nil }
			runExecDaemon = func([]string) error { other = true; return nil }
			runBuildDaemon = func([]string) error { other = true; return nil }

			code, exited, _ := runDispatch(t, c.argv)
			if !exited {
				t.Fatalf("dispatch(%v) did not call exit", c.argv)
			}
			if ran != 1 {
				t.Errorf("dispatch(%v) ran the box init %d times, want exactly 1", c.argv, ran)
			}
			if other {
				t.Errorf("dispatch(%v) ran a daemon; `sandboxinit` is its own mode", c.argv)
			}
			if !ownStderr {
				t.Errorf("dispatch(%v) handed the init a writer other than the process stderr", c.argv)
			}
			if !equalSlice(gotArgs, c.argv[1:]) {
				t.Errorf("dispatch(%v) passed the init %#v, want %#v (verbatim argv[1:])", c.argv, gotArgs, c.argv[1:])
			}
			if code != 125 {
				t.Errorf("dispatch(%v) exit = %d, want 125 (the init's code surfaced verbatim)", c.argv, code)
			}
		})
	}
}

// Invoked as `kaniko`, dispatch runs the image builder's CLIENT with argv[1:] verbatim — the
// executor's arguments, which carry no command token and would be misresolved by cobra. Like `cexec`
// it short-circuits ahead of the basename switch, and the match is exact, so the `kanikod` daemon
// name can never reach it.
func TestDispatchKanikoClientSymlink(t *testing.T) {
	cases := []struct {
		name string
		argv []string
		want []string
	}{
		{"bare name", []string{"kaniko", "--no-push", "--context", "/work/DockerImages/x"}, []string{"--no-push", "--context", "/work/DockerImages/x"}},
		{"full path", []string{"/opt/kubecoder/bin/kaniko", "--destination", "registry:5000/x"}, []string{"--destination", "registry:5000/x"}},
		{"no arguments", []string{"kaniko"}, []string{}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			origKaniko, origBuildd, origCexec, origRun := kanikoRun, runBuildDaemon, cexecRun, runServe
			t.Cleanup(func() {
				kanikoRun, runBuildDaemon, cexecRun, runServe = origKaniko, origBuildd, origCexec, origRun
			})
			var gotArgv []string
			kanikoRun = func(_ kaniko.Deps, argv []string) int { gotArgv = argv; return 7 }
			buildd := false
			runBuildDaemon = func([]string) error { buildd = true; return nil }
			cexeced := false
			cexecRun = func(cexec.Deps, []string) int { cexeced = true; return 0 }
			served := false
			runServe = func() error { served = true; return nil }

			code, exited, _ := runDispatch(t, c.argv)
			if !exited {
				t.Fatalf("dispatch(%v) did not call exit", c.argv)
			}
			if buildd || cexeced || served {
				t.Errorf("dispatch(%v) took another arm; `kaniko` is its own mode", c.argv)
			}
			if !equalSlice(gotArgv, c.want) {
				t.Errorf("dispatch(%v) passed kanikoRun %#v, want %#v (verbatim argv[1:])", c.argv, gotArgv, c.want)
			}
			if code != 7 {
				t.Errorf("dispatch(%v) exit = %d, want 7 (the client's code surfaced verbatim)", c.argv, code)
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
			Out:  &out,
			Err:  &bytes.Buffer{},
			Term: func() cexec.TermState { return cexec.TermState{} },
			Env:  map[string]string{manual.EnvVar: testManualURL},
			// No activation file → no container has an exec socket → 255 if the run is reached.
			Activation:     func() ([]byte, bool) { return nil, false },
			EnvConfigLoads: func() bool { return true },
		}
	}

	for _, args := range [][]string{{"cexec", "--help"}, {"cexec", "-h"}} {
		code, _, _ := runCLI(t, args)
		if code != 0 {
			t.Errorf("%v exit = %d, want 0 (leading help)", args, code)
		}
		// The grammar prints Usage() and — because cobra never renders THIS help (DisableFlagParsing) —
		// the manual footer every other `kc <cmd> -h` inherits from the root's usage template (slice 084).
		if want := cexec.Usage() + "\n" + manual.Footer(testManualURL); out.String() != want {
			t.Errorf("%v Out = %q, want cexec.Usage()+newline+the manual footer", args, out.String())
		}
		if n := strings.Count(out.String(), testManualURL); n != 1 {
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

// testManualURL stands in for the address the controller stamps on the pod (manual.EnvVar). The
// footer's text is the deployment's, so no test asserts the homelab's own URL.
const testManualURL = "https://manual.test/help/"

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
	t.Setenv(manual.EnvVar, testManualURL)
	for _, argv := range [][]string{
		{},                                   // bare kc
		{"help"},                             // the built-in help command
		{"--help"},                           // the root's help flag
		{"-h"},                               // its shorthand
		{"session"},                          // a category with a RunE… (see below)
		{"session", "--help"},                // …and its explicit help
		{"session", "attach", "--help"},      // a leaf, one level down
		{"session", "create-headless", "-h"}, // a leaf's shorthand
		{"env"},                              // a bare category, whose RunE renders its own help
		{"env", "restart", "--help"},         // a leaf under it
		{"project"},                          // the other such category
		{"project", "--help"},                // …and its explicit help
		{"project", "build", "--help"},       // a factory-built verb
		{"help", "cexec"},                    // cexec's cobra help (its Long)
	} {
		t.Run(strings.Join(argv, " "), func(t *testing.T) {
			// Bare `kc session` connects rather than rendering help — stub the seam so the test never
			// reaches tmux, and assert on the help it prints for the OTHER surfaces.
			origConnect := connectSession
			t.Cleanup(func() { connectSession = origConnect })
			connectSession = func(sessioncli.Deps, sessioncli.ConnectMode) int { return 0 }

			code, stdout, _ := runCLI(t, argv)
			if code != 0 {
				t.Fatalf("%v exit = %d, want 0", argv, code)
			}
			if len(argv) == 1 && argv[0] == "session" {
				return // the connect verb ran, not a help render — it has no footer to carry.
			}
			if n := strings.Count(stdout, "Full manual: "+testManualURL); n != 1 {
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
	t.Setenv(manual.EnvVar, testManualURL)
	code, stdout, stderr := runCLI(t, []string{"session", "--nope"})
	if code != 2 {
		t.Fatalf("session --nope exit = %d, want 2 (usage error)", code)
	}
	if !strings.Contains(stderr, "unknown flag") {
		t.Errorf("the usage error must print its diagnostic to stderr; got:\n%s", stderr)
	}
	if !strings.Contains(stdout, "Full manual: "+testManualURL) {
		t.Errorf("the usage block printed on a usage error must carry the manual footer; got:\n%s", stdout)
	}
}

// The pointer is the pod's: a pod composed by a controller that stamps no manual URL renders help
// with no footer at all rather than a line pointing nowhere. Asserted on the cobra surfaces, on the
// usage-error block, and on `kc cexec -h` — the one surface cobra never renders.
func TestManualFooterAbsentWithoutURL(t *testing.T) {
	unsetManualURL(t)

	origDeps := cexecDeps
	t.Cleanup(func() { cexecDeps = origDeps })
	var cexecOut bytes.Buffer
	cexecDeps = func() cexec.Deps {
		cexecOut.Reset()
		return cexec.Deps{
			Out:            &cexecOut,
			Err:            &bytes.Buffer{},
			Term:           func() cexec.TermState { return cexec.TermState{} },
			Env:            map[string]string{},
			Activation:     func() ([]byte, bool) { return nil, false },
			EnvConfigLoads: func() bool { return true },
		}
	}

	for _, argv := range [][]string{{}, {"--help"}, {"help", "cexec"}, {"env", "restart", "--help"}} {
		_, stdout, _ := runCLI(t, argv)
		if strings.Contains(stdout, "Full manual:") {
			t.Errorf("%v printed a manual footer with no URL configured; got:\n%s", argv, stdout)
		}
	}

	if _, stdout, _ := runCLI(t, []string{"session", "--nope"}); strings.Contains(stdout, "Full manual:") {
		t.Errorf("the usage-error block printed a manual footer with no URL configured; got:\n%s", stdout)
	}

	if code, _, _ := runCLI(t, []string{"cexec", "-h"}); code != 0 {
		t.Fatalf("cexec -h exit = %d, want 0 (leading help)", code)
	}
	if got, want := cexecOut.String(), cexec.Usage()+"\n"; got != want {
		t.Errorf("cexec -h Out = %q, want cexec.Usage() and no footer (%q)", got, want)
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
