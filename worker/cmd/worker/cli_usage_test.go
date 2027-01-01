package main

import (
	"os"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cexec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/envcheckcli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/lifecyclecli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/projectcli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/renamecli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sessioncli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/timercli"
)

// --- slice 081: no `kc` rejection is ever silent ---
//
// Every command in the tree dropped SilenceErrors/SilenceUsage, so a cobra-raised rejection (an
// unknown/bad flag, a parse error, an Args-validator failure) now prints its own diagnostic instead of
// exiting 2 with zero bytes of output. The two shapes, and the two writers they use, are pinned here.
//
// WRITER ROUTING (cobra v1.9.1, command.go:1158-1167 — both writers are the ROOT's):
//   - the error line goes through PrintErrln → ErrOrStderr() → the root's ERR writer;
//   - the usage block goes through Println(UsageString()) → OutOrStderr() → the root's OUT writer.
//
// In PRODUCTION dispatch sets neither writer, so both fall back to os.Stderr (decision A1: the
// operator/agent sees the error line AND the usage block on stderr). Under the runCLI harness the two
// writers are DISTINCT buffers, so the assertions below are necessarily per-buffer: error line in
// stderr, usage block in stdout. That split is an artefact of the harness, not a bug — see
// TestRootWritersDefaultToProcessStreams, which pins the production routing directly.

// stubAllSeams replaces EVERY action seam with a recording no-op and restores them after the test. A
// cobra-rejected invocation must be rejected BEFORE RunE, so the returned counter is the falsifiable
// "no seam ran" assertion — and it keeps a mis-parsed argv from ever reaching a real tmux/network/k8s
// call from a unit test.
func stubAllSeams(t *testing.T) *int {
	t.Helper()

	origConnect, origAttach := connectSession, attachSession
	origCexec := cexecRun
	origRestart, origStop, origRename := envRestart, envStop, envRename
	origCheck := envCheck
	origRun, origList, origInfo := projectRun, projectList, projectInfo
	origHeadless, origSend := createHeadlessSession, sendSession
	origInterrupt, origStatus, origEnd := interruptSession, statusSession, endSession
	origSessionList := listSessions
	origTimerCreate, origTimerList, origTimerDelete := timerCreate, timerList, timerDelete
	t.Cleanup(func() {
		connectSession, attachSession = origConnect, origAttach
		cexecRun = origCexec
		envRestart, envStop, envRename = origRestart, origStop, origRename
		envCheck = origCheck
		projectRun, projectList, projectInfo = origRun, origList, origInfo
		createHeadlessSession, sendSession = origHeadless, origSend
		interruptSession, statusSession, endSession = origInterrupt, origStatus, origEnd
		listSessions = origSessionList
		timerCreate, timerList, timerDelete = origTimerCreate, origTimerList, origTimerDelete
	})

	var calls int
	bump := func() int { calls++; return 0 }
	connectSession = func(sessioncli.Deps, sessioncli.ConnectMode) int { return bump() }
	attachSession = func(sessioncli.AttachDeps, []string) int { return bump() }
	cexecRun = func(cexec.Deps, []string) int { return bump() }
	envRestart = func(lifecyclecli.Deps) int { return bump() }
	envStop = func(lifecyclecli.Deps) int { return bump() }
	envRename = func(renamecli.Deps, string) int { return bump() }
	envCheck = func(envcheckcli.Deps, string) int { return bump() }
	projectRun = func(projectcli.Deps, string, []string, bool) int { return bump() }
	projectList = func(projectcli.Deps, bool) int { return bump() }
	projectInfo = func(projectcli.Deps) int { return bump() }
	createHeadlessSession = func(sessioncli.DriveDeps, contracts.HeadlessCreateRequest) int { return bump() }
	sendSession = func(sessioncli.DriveDeps, string, string, string, bool) int { return bump() }
	interruptSession = func(sessioncli.DriveDeps, string) int { return bump() }
	statusSession = func(sessioncli.DriveDeps, string, bool) int { return bump() }
	endSession = func(sessioncli.DriveDeps, string) int { return bump() }
	listSessions = func(sessioncli.ListDeps, bool) int { return bump() }
	timerCreate = func(timercli.Deps, timercli.CreateArgs) int { return bump() }
	timerList = func(timercli.Deps, bool) int { return bump() }
	timerDelete = func(timercli.Deps, string) int { return bump() }
	return &calls
}

// TestUsageRejectionsPrintDiagnostic: for EVERY command cobra can reject, the rejection prints the
// error line (err writer) naming the offence PLUS the usage block (out writer) for that exact command,
// and exits 2 — no seam runs. This is the execute-error shape: the `session` parent already produced
// it, and every newly-unsilenced command now produces it too.
//
// The first seven cases are the reproductions from the slice, each of which printed ZERO bytes before
// this change. The rest give every newly-unsilenced command its own rejection — including all FOUR
// project execution verbs, which share one constructor (newProjectVerbCmd), so proving one proves
// nothing about the other three REGISTRATIONS.
func TestUsageRejectionsPrintDiagnostic(t *testing.T) {
	cases := []struct {
		name string
		argv []string
		// substrings that must appear in the error line (stable across cobra/pflag wording changes:
		// the offence class plus the offending flag/arg name).
		wantErr []string
		// the command path the usage block must be FOR (cobra renders it in the Usage: line).
		wantUsage string
	}{
		// --- the `kc project` reproductions (card #203) ---
		{"project list unknown flag", []string{"project", "list", "--project", "frontend"},
			[]string{"unknown flag", "--project"}, "kc project list"},
		{"project list unknown shorthand", []string{"project", "list", "-v"},
			[]string{"unknown shorthand flag", "v"}, "kc project list"},
		{"project info unknown shorthand", []string{"project", "info", "-v"},
			[]string{"unknown shorthand flag", "v"}, "kc project info"},
		{"project list stray positional", []string{"project", "list", "strayarg"},
			[]string{"unknown command", "strayarg"}, "kc project list"},
		{"project build bogus flag", []string{"project", "build", "--bogus-flag"},
			[]string{"unknown flag", "--bogus-flag"}, "kc project build"},

		// --- the `kc session` reproductions (card #184) ---
		{"session status without a name", []string{"session", "status"},
			[]string{"accepts 1 arg(s), received 0"}, "kc session status"},
		{"session send with the prompt as a stray positional", []string{"session", "send", "claude", "do the thing"},
			[]string{"accepts 1 arg(s), received 2"}, "kc session send"},

		// --- the rest of the newly-unsilenced session tree ---
		{"session bogus flag", []string{"session", "--nope"},
			[]string{"unknown flag", "--nope"}, "kc session"},
		{"session mutually-exclusive mode flags", []string{"session", "--new", "--ui"},
			[]string{"none of the others can be", "new", "ui"}, "kc session"},
		{"session attach unknown --cwd", []string{"session", "attach", "mysess", "--cwd", "/work/x"},
			[]string{"unknown flag", "--cwd"}, "kc session attach"},
		{"the retired session create verb", []string{"session", "create"},
			[]string{"unknown command", "create"}, "kc session"},
		{"the retired session reconnect verb", []string{"session", "reconnect"},
			[]string{"unknown command", "reconnect"}, "kc session"},
		{"session attach bogus flag", []string{"session", "attach", "--nope"},
			[]string{"unknown flag", "--nope"}, "kc session attach"},
		{"session create-headless bogus flag", []string{"session", "create-headless", "--nope"},
			[]string{"unknown flag", "--nope"}, "kc session create-headless"},
		{"session interrupt without a name", []string{"session", "interrupt"},
			[]string{"accepts 1 arg(s), received 0"}, "kc session interrupt"},
		{"session end without a name", []string{"session", "end"},
			[]string{"accepts 1 arg(s), received 0"}, "kc session end"},
		// the session PARENT was never silenced — it is the reference shape, kept green here.
		{"session stray token", []string{"session", "bogus"},
			[]string{"unknown command", "bogus"}, "kc session"},

		// --- env ---
		{"env restart bogus flag", []string{"env", "restart", "--nope"},
			[]string{"unknown flag", "--nope"}, "kc env restart"},
		{"env stop stray token", []string{"env", "stop", "now"},
			[]string{"unknown command", "now"}, "kc env stop"},
		{"env rename without a name", []string{"env", "rename"},
			[]string{"accepts 1 arg(s), received 0"}, "kc env rename"},
		{"env check without a file", []string{"env", "check"},
			[]string{"accepts 1 arg(s), received 0"}, "kc env check"},
		{"env check bogus flag", []string{"env", "check", "--repo", "a/b", "config.yaml"},
			[]string{"unknown flag", "--repo"}, "kc env check"},

		// --- timer: the flag rules cobra enforces before create's RunE, and the positional rules ---
		{"timer create without a title", []string{"timer", "create", "--cron", "* * * * *", "--prompt-file", "-"},
			[]string{"required flag", "title"}, "kc timer create"},
		{"timer create without a prompt file", []string{"timer", "create", "--title", "t", "--cron", "* * * * *"},
			[]string{"required flag", "prompt-file"}, "kc timer create"},
		{"timer create with neither --at nor --cron", []string{"timer", "create", "--title", "t", "--prompt-file", "-"},
			[]string{"at least one of the flags", "at", "cron"}, "kc timer create"},
		{"timer create with both --at and --cron", []string{"timer", "create", "--title", "t", "--prompt-file", "-",
			"--at", "2026-09-20T09:00:00+02:00", "--cron", "* * * * *"},
			[]string{"none of the others can be", "at", "cron"}, "kc timer create"},
		{"timer create with the prompt as a positional", []string{"timer", "create", "--title", "t", "--cron", "* * * * *",
			"--prompt-file", "-", "do the thing"},
			[]string{"unknown command", "do the thing"}, "kc timer create"},
		{"timer list stray positional", []string{"timer", "list", "strayarg"},
			[]string{"unknown command", "strayarg"}, "kc timer list"},
		{"timer delete without an id", []string{"timer", "delete"},
			[]string{"accepts 1 arg(s), received 0"}, "kc timer delete"},
		{"timer delete with two ids", []string{"timer", "delete", "a", "b"},
			[]string{"accepts 1 arg(s), received 2"}, "kc timer delete"},

		// --- the category parents: a typo'd subcommand rejects rather than succeeding (slice 098) ---
		{"env stray token", []string{"env", "bogus"},
			[]string{"unknown command", "bogus"}, "kc env"},
		{"timer stray token", []string{"timer", "bogus"},
			[]string{"unknown command", "bogus"}, "kc timer"},
		{"project stray token", []string{"project", "bogus"},
			[]string{"unknown command", "bogus"}, "kc project"},

		// --- all four project execution verbs (one shared constructor, four registrations) ---
		{"project setup bogus flag", []string{"project", "setup", "--bogus-flag"},
			[]string{"unknown flag", "--bogus-flag"}, "kc project setup"},
		{"project test bogus flag", []string{"project", "test", "--bogus-flag"},
			[]string{"unknown flag", "--bogus-flag"}, "kc project test"},
		{"project lint bogus flag", []string{"project", "lint", "--bogus-flag"},
			[]string{"unknown flag", "--bogus-flag"}, "kc project lint"},
	}

	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			calls := stubAllSeams(t)

			code, stdout, stderr := runCLI(t, c.argv)

			if code != 2 {
				t.Fatalf("%v exit = %d, want 2 (usage error)", c.argv, code)
			}
			if *calls != 0 {
				t.Errorf("%v ran an action seam %d times, want 0 (cobra rejects before RunE)", c.argv, *calls)
			}
			// NOT SILENT — the whole point of the slice.
			if strings.TrimSpace(stderr) == "" && strings.TrimSpace(stdout) == "" {
				t.Fatalf("%v printed NOTHING and exited 2 — every rejection must print its diagnostic", c.argv)
			}
			// The error line: cobra's `Error: <message>` on the root's ERR writer.
			if !strings.Contains(stderr, "Error:") {
				t.Errorf("%v: no `Error:` line on the err writer; got:\n%s", c.argv, stderr)
			}
			for _, want := range c.wantErr {
				if !strings.Contains(stderr, want) {
					t.Errorf("%v: error line missing %q; got:\n%s", c.argv, want, stderr)
				}
			}
			// The usage block: on the root's OUT writer (os.Stderr in production), and it must be the
			// usage of the command that was rejected, not some ancestor's.
			if !strings.Contains(stdout, "Usage:") {
				t.Errorf("%v: no usage block on the out writer; got:\n%s", c.argv, stdout)
			}
			if !strings.Contains(stdout, c.wantUsage) {
				t.Errorf("%v: usage block is not for %q; got:\n%s", c.argv, c.wantUsage, stdout)
			}
		})
	}
}

// TestProjectVerbUnknownPositionalComponent: a positional on an execution verb is a component name,
// so cobra rejects none; a name the manifest lacks is the runner's own rejection — exit 2, its line
// naming the name and the known components, never calling it a `--project` value — and nothing runs.
// Being self-reported, it carries no cobra error line and no usage block.
func TestProjectVerbUnknownPositionalComponent(t *testing.T) {
	for _, verb := range []string{"setup", "build", "test", "lint"} {
		t.Run(verb, func(t *testing.T) {
			r, errb := stubProjectRunner(t, projectManifestFixture)

			code, stdout, stderr := runCLI(t, []string{"project", verb, "strayarg"})
			if code != 2 {
				t.Fatalf("kc project %s strayarg exit = %d, want 2", verb, code)
			}
			want := "kc project: unknown component(s): strayarg (known: root, worker, manual)\n"
			if errb.String() != want {
				t.Errorf("rejection = %q, want %q", errb.String(), want)
			}
			if len(r.ran) != 0 {
				t.Errorf("ran %q, want nothing (rejected before any statement)", r.ran)
			}
			if stdout != "" || stderr != "" {
				t.Errorf("cobra wrote stdout=%q stderr=%q; the runner's rejection carries no cobra diagnostic", stdout, stderr)
			}
		})
	}
}

// TestRootUnknownCommandKeepsPointerShape: the ROOT keeps its own (different) shape — a Find-error
// prints the error line plus a `Run 'kc --help' for usage.` pointer, both on the err writer, and NO
// usage block. Deleting the tree's Silence* flags must not "align" the root to the usage-block shape
// (the root never carried silencing, and cobra routes Find-errors through a different branch).
func TestRootUnknownCommandKeepsPointerShape(t *testing.T) {
	stubAllSeams(t)

	code, stdout, stderr := runCLI(t, []string{"bogus"})
	if code != 2 {
		t.Fatalf("kc bogus exit = %d, want 2", code)
	}
	for _, want := range []string{"unknown command", "bogus", "Run 'kc --help' for usage."} {
		if !strings.Contains(stderr, want) {
			t.Errorf("kc bogus stderr missing %q; got:\n%s", want, stderr)
		}
	}
	if strings.Contains(stdout, "Usage:") {
		t.Errorf("kc bogus printed a usage block — the root's Find-error prints a --help pointer instead; got:\n%s", stdout)
	}
}

// TestSelfReportedErrorsCarryNoUsageBlock: a command that reports its OWN error and exits its own code
// through the `exit` seam (then `return nil`) must NOT gain a usage block now that SilenceUsage is
// gone. `session attach` is the pin here — it deliberately has no Args validator, so Attach owns the
// positional-count check (its own message, exit 2) and cobra must add nothing. (An unrecognised
// `--output` value and `create-headless -e <malformed>` carry the same pin inside their own tests.)
func TestSelfReportedErrorsCarryNoUsageBlock(t *testing.T) {
	orig := attachSession
	t.Cleanup(func() { attachSession = orig })
	var gotArgs []string
	// Stand in for Attach's own wrong-count branch: it prints its message itself and returns 2.
	attachSession = func(_ sessioncli.AttachDeps, args []string) int { gotArgs = args; return 2 }

	code, stdout, stderr := runCLI(t, []string{"session", "attach"})
	if code != 2 {
		t.Fatalf("session attach (no name) exit = %d, want 2 (Attach's own code)", code)
	}
	if len(gotArgs) != 0 {
		t.Errorf("Attach received args %#v, want [] (it owns the count check)", gotArgs)
	}
	if strings.Contains(stdout, "Usage:") {
		t.Errorf("session attach gained a usage block — RunE returns nil, so cobra must add nothing; got:\n%s", stdout)
	}
	if strings.Contains(stderr, "Error:") {
		t.Errorf("session attach gained a cobra error line — Attach reports itself; got:\n%s", stderr)
	}
}

// TestSuccessPathsPrintNothingExtra: the no-op-on-success invariant. Silencing only ever suppressed
// cobra's own error/usage print, which happens ONLY when Execute() returns non-nil — and every RunE
// returns nil. So deleting it must leave success transcripts byte-for-byte unchanged: nothing on
// either writer, and the seam's exit code surfaced verbatim.
func TestSuccessPathsPrintNothingExtra(t *testing.T) {
	cases := []struct {
		argv []string
		want int
	}{
		{[]string{"session"}, 0},
		{[]string{"session", "--new"}, 0},
		{[]string{"session", "--ui"}, 0},
		{[]string{"session", "attach", "mysess"}, 0},
		{[]string{"session", "create-headless", "--agent", "reviewer"}, 0},
		{[]string{"session", "send", "claude"}, 0},
		{[]string{"session", "interrupt", "claude"}, 0},
		{[]string{"session", "status", "claude", "--output=json"}, 0},
		{[]string{"session", "end", "claude"}, 0},
		{[]string{"env", "restart"}, 0},
		{[]string{"env", "stop"}, 0},
		{[]string{"env", "rename", "newname"}, 0},
		{[]string{"env", "check", "config.yaml"}, 0},
		{[]string{"timer", "create", "--title", "t", "--cron", "0 3 * * *", "--prompt-file", "-"}, 0},
		{[]string{"timer", "list", "--output", "json"}, 0},
		{[]string{"timer", "delete", "3f9a1c2e"}, 0},
		{[]string{"project", "build", "--project", "a,b", "-v"}, 0},
		{[]string{"project", "list", "--output", "json"}, 0},
		{[]string{"project", "info"}, 0},
		{[]string{"cexec", "toolbox", "echo", "hi"}, 0},
	}
	for _, c := range cases {
		t.Run(strings.Join(c.argv, " "), func(t *testing.T) {
			calls := stubAllSeams(t)

			code, stdout, stderr := runCLI(t, c.argv)
			if code != c.want {
				t.Fatalf("%v exit = %d, want %d (the seam's code, surfaced verbatim)", c.argv, code, c.want)
			}
			if *calls != 1 {
				t.Errorf("%v ran the action seam %d times, want exactly 1", c.argv, *calls)
			}
			if stdout != "" {
				t.Errorf("%v wrote to the out writer on success: %q (cobra must add nothing)", c.argv, stdout)
			}
			if stderr != "" {
				t.Errorf("%v wrote to the err writer on success: %q (cobra must add nothing)", c.argv, stderr)
			}
		})
	}
}

// TestCexecArgvSurvivesUnsilencing: cexec's DisableFlagParsing contract is unaffected by dropping its
// (provably dead — no flag parsing, no Args validator) Silence* flags: the post-`cexec` argv still
// reaches the seam verbatim, its own exit code still surfaces, and cobra prints no diagnostic of its
// own (cexec's usage errors are its grammar's 255, never the tree's usage 2).
func TestCexecArgvSurvivesUnsilencing(t *testing.T) {
	orig := cexecRun
	t.Cleanup(func() { cexecRun = orig })
	var got []string
	cexecRun = func(_ cexec.Deps, argv []string) int { got = argv; return 125 }

	argv := []string{"cexec", "toolbox", "-s", "--", "--help"}
	code, stdout, stderr := runCLI(t, argv)
	if code != 125 {
		t.Fatalf("%v exit = %d, want 125 (cexecRun's code, surfaced verbatim)", argv, code)
	}
	if !equalSlice(got, argv[1:]) {
		t.Errorf("cexec seam received %#v, want %#v (verbatim; cobra must not touch it)", got, argv[1:])
	}
	if stdout != "" || stderr != "" {
		t.Errorf("cexec produced cobra output (out=%q err=%q); its grammar is the sole reporter", stdout, stderr)
	}
}

// TestRootWritersDefaultToProcessStreams: the PRODUCTION routing pin the runCLI harness cannot make
// (it sets the writers itself). On a freshly-constructed root, with nothing set:
//   - OutOrStderr() is os.Stderr — so cobra's usage block lands on STDERR in the real binary
//     (decision A1: the error line and the usage block both go to stderr);
//   - OutOrStdout() is os.Stdout — so bare `kc`, `--help`, and every plain-parent help render still go
//     to STDOUT (docs/binary-modes.md, the help model).
//
// These two share ONE writer field, which is why the tempting "SetOut(os.Stderr) so the usage block
// shows up in the err buffer" repair is wrong: it would divert every help render to stderr.
func TestRootWritersDefaultToProcessStreams(t *testing.T) {
	root := newRootCmd()

	if got := root.OutOrStderr(); got != os.Stderr {
		t.Errorf("newRootCmd().OutOrStderr() = %v, want os.Stderr (cobra's usage block must reach stderr in production)", got)
	}
	if got := root.OutOrStdout(); got != os.Stdout {
		t.Errorf("newRootCmd().OutOrStdout() = %v, want os.Stdout (help still renders to stdout)", got)
	}
	if got := root.ErrOrStderr(); got != os.Stderr {
		t.Errorf("newRootCmd().ErrOrStderr() = %v, want os.Stderr (cobra's error line)", got)
	}
}

// TestProductionSourceNeverSilencesOrRebindsWriters: the grep-able guard behind the two invariants
// above. Production code must (a) carry NO Silence* flag anywhere in the tree — that is the whole
// slice — and (b) set NO out/err writer on the root, or the usage block would stop reaching stderr
// (and, with SetOut, help would stop reaching stdout). Only the test harness may bind writers.
func TestProductionSourceNeverSilencesOrRebindsWriters(t *testing.T) {
	for _, file := range []string{"cli.go", "main.go"} {
		src, err := os.ReadFile(file)
		if err != nil {
			t.Fatalf("read %s: %v", file, err)
		}
		for _, banned := range []string{"SilenceErrors", "SilenceUsage"} {
			if strings.Contains(string(src), banned+":") {
				t.Errorf("%s sets %s — no command in the kc tree may silence cobra (slice 081)", file, banned)
			}
		}
		for _, banned := range []string{"SetOut(", "SetErr(", "SetOutput("} {
			if strings.Contains(string(src), banned) {
				t.Errorf("%s calls %s — production must bind NO writer on the root (only tests do); "+
					"binding out would divert help off stdout and the usage block off stderr", file, banned)
			}
		}
	}
}
