package main

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/spf13/cobra"

	"github.com/pvginkel/KubeCoder/worker/internal/cexec"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/projectcli"
	"github.com/pvginkel/KubeCoder/worker/internal/synccli"
)

// The completion fixture: one running interactive session, one STOPPED interactive session (the
// attach-poll case ruling Q6 mandates a test for), and one headless session — so every per-verb
// filter has both a candidate to keep and a candidate to drop.
var completionFixture = []contracts.SessionView{
	{Name: "claude", Mode: contracts.SessionModeInteractive, State: contracts.SessionStateRunning},
	{Name: "claude-2", Mode: contracts.SessionModeInteractive, State: contracts.SessionStateStopped},
	{Name: "batch-1", Mode: contracts.SessionModeHeadless, State: contracts.SessionStateRunning},
}

// stubSessionCandidates replaces the loopback session source with a fixture (ok=true) or a failed
// read (ok=false), and reports how many times the completion path consulted it.
func stubSessionCandidates(t *testing.T, views []contracts.SessionView, ok bool) *int {
	t.Helper()
	orig := sessionCandidates
	t.Cleanup(func() { sessionCandidates = orig })

	calls := 0
	sessionCandidates = func() ([]contracts.SessionView, bool) {
		calls++
		return views, ok
	}
	return &calls
}

// sessionVerb returns the named `kc session` subcommand's completion function, failing the test if
// the verb carries none.
func sessionVerb(t *testing.T, name string) (*cobra.Command, cobra.CompletionFunc) {
	t.Helper()
	cmd := findCmd(t, findCmd(t, newRootCmd(), "session"), name)
	if cmd.ValidArgsFunction == nil {
		t.Fatalf("session %s carries no ValidArgsFunction; its <name> positional must complete", name)
	}
	return cmd, cmd.ValidArgsFunction
}

// All five name-taking session verbs complete their positional; the two that take none do not (a
// completion function there would offer names where no name is accepted).
func TestSessionVerbsCarryNameCompletion(t *testing.T) {
	session := findCmd(t, newRootCmd(), "session")
	for _, name := range []string{"attach", "send", "interrupt", "status", "end"} {
		if findCmd(t, session, name).ValidArgsFunction == nil {
			t.Errorf("session %s must complete its <name> positional", name)
		}
	}
	for _, name := range []string{"list", "create-headless"} {
		if findCmd(t, session, name).ValidArgsFunction != nil {
			t.Errorf("session %s takes no positional; it must not register a name completion", name)
		}
	}
}

// Ruling Q6: `kc session attach` offers INTERACTIVE sessions only (its liveness check is tmux-only),
// filtered on Mode and never on State — and its stopped candidate arrives in cobra's
// `name\tdescription` form, so the 10s poll cost is visible before the name is chosen.
func TestAttachCompletionOffersStoppedInteractiveLabelled(t *testing.T) {
	stubSessionCandidates(t, completionFixture, true)
	cmd, complete := sessionVerb(t, "attach")

	got, directive := complete(cmd, nil, "")
	want := []string{"claude", "claude-2\tstopped - attach waits up to 10s for it to come back"}
	if !equalSlice(got, want) {
		t.Errorf("attach candidates = %q, want %q (interactive only; the stopped one labelled)", got, want)
	}
	if directive != cobra.ShellCompDirectiveNoFileComp {
		t.Errorf("directive = %v, want NoFileComp (names were offered; filenames must not be)", directive)
	}
}

// `send` and `interrupt` are headless-only — they reject an interactive target — so they offer the
// headless names alone, and bare: descriptions are attach's alone.
func TestHeadlessVerbsCompleteHeadlessNamesOnly(t *testing.T) {
	for _, verb := range []string{"send", "interrupt"} {
		t.Run(verb, func(t *testing.T) {
			stubSessionCandidates(t, completionFixture, true)
			cmd, complete := sessionVerb(t, verb)

			got, directive := complete(cmd, nil, "")
			if !equalSlice(got, []string{"batch-1"}) {
				t.Errorf("%s candidates = %q, want [batch-1] (headless only)", verb, got)
			}
			if directive != cobra.ShellCompDirectiveNoFileComp {
				t.Errorf("%s directive = %v, want NoFileComp", verb, directive)
			}
		})
	}
}

// `status` and `end` accept both kinds, so they filter nothing — and carry no descriptions.
func TestStatusAndEndCompleteBothKinds(t *testing.T) {
	for _, verb := range []string{"status", "end"} {
		t.Run(verb, func(t *testing.T) {
			stubSessionCandidates(t, completionFixture, true)
			cmd, complete := sessionVerb(t, verb)

			got, _ := complete(cmd, nil, "")
			if !equalSlice(got, []string{"claude", "claude-2", "batch-1"}) {
				t.Errorf("%s candidates = %q, want every session, both kinds, unfiltered", verb, got)
			}
			for _, c := range got {
				if strings.Contains(c, "\t") {
					t.Errorf("%s candidate %q carries a description; only attach labels its rows", verb, c)
				}
			}
		})
	}
}

// A failed loopback read offers nothing at every verb and returns the DEFAULT directive, so the shell
// keeps its own filename completion (never NoFileComp, never an error directive). Silence on the
// streams the shell parses is asserted where it can actually fail — see the hung-daemon test below.
func TestCompletionFailureOffersNothingAtEveryVerb(t *testing.T) {
	for _, verb := range []string{"attach", "send", "interrupt", "status", "end"} {
		t.Run(verb, func(t *testing.T) {
			stubSessionCandidates(t, nil, false)
			cmd, complete := sessionVerb(t, verb)

			got, directive := complete(cmd, nil, "")
			if len(got) != 0 {
				t.Errorf("%s candidates = %q on a failed read, want none", verb, got)
			}
			if directive != cobra.ShellCompDirectiveDefault {
				t.Errorf("%s directive = %v, want Default (the shell falls back to filename completion)", verb, directive)
			}
		})
	}
}

// Names are offered for the FIRST positional only. Cobra calls a ValidArgsFunction at every
// positional index regardless of the command's Args validator, so the guard is the completion
// function's own — and it short-circuits before any read.
func TestSessionCompletionOffersFirstPositionalOnly(t *testing.T) {
	calls := stubSessionCandidates(t, completionFixture, true)
	cmd, complete := sessionVerb(t, "status")

	got, _ := complete(cmd, []string{"claude"}, "")
	if len(got) != 0 {
		t.Errorf("candidates at the second positional = %q, want none", got)
	}
	if *calls != 0 {
		t.Errorf("the session source was read %d times past the first positional, want 0", *calls)
	}
}

// The production source reads the daemon's loopback list and reports ok=false — no candidates, no
// panic, no output — for every way that read can fail.
func TestLoopbackSessionsFailureModes(t *testing.T) {
	body := `{"sessions":[{"name":"claude","mode":"interactive","state":"running","cwd":"proj","lastActivityAt":"2026-06-19T12:00:00Z","title":"t"}]}`
	serve := func(status int, payload string) *httptest.Server {
		return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/local/sessions" {
				t.Errorf("completion read hit %s, want /local/sessions", r.URL.Path)
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(status)
			_, _ = w.Write([]byte(payload))
		}))
	}

	t.Run("ok", func(t *testing.T) {
		srv := serve(http.StatusOK, body)
		defer srv.Close()

		views, ok := loopbackSessions(srv.URL)
		if !ok || len(views) != 1 || views[0].Name != "claude" {
			t.Fatalf("loopbackSessions = %+v, %v; want the one decoded session and ok", views, ok)
		}
	})

	t.Run("non-200", func(t *testing.T) {
		srv := serve(http.StatusInternalServerError, `{"title":"boom"}`)
		defer srv.Close()

		if views, ok := loopbackSessions(srv.URL); ok || views != nil {
			t.Fatalf("loopbackSessions = %+v, %v; want no candidates on a non-200", views, ok)
		}
	})

	t.Run("undecodable body", func(t *testing.T) {
		srv := serve(http.StatusOK, `not json`)
		defer srv.Close()

		if views, ok := loopbackSessions(srv.URL); ok || views != nil {
			t.Fatalf("loopbackSessions = %+v, %v; want no candidates on a decode failure", views, ok)
		}
	})

	t.Run("daemon down", func(t *testing.T) {
		srv := serve(http.StatusOK, body)
		srv.Close() // nothing is listening: the dial is refused, as on a pod whose daemon is not up

		if views, ok := loopbackSessions(srv.URL); ok || views != nil {
			t.Fatalf("loopbackSessions = %+v, %v; want no candidates when the daemon is unreachable", views, ok)
		}
	})
}

// completionTimeout sits in the ruling's acceptable range. What binds it to the production read is
// the hung-daemon test below; this pins the value that test measures.
func TestCompletionTimeoutIsShort(t *testing.T) {
	if completionTimeout < 200*time.Millisecond || completionTimeout > 500*time.Millisecond {
		t.Errorf("completionTimeout = %v, want 200-500ms (a TAB press must not wait out a sick daemon)", completionTimeout)
	}
}

// A daemon that accepts the connection and never answers is the failure mode the short deadline
// exists for, and the only one that can hang the operator's shell. The completion path runs REAL
// here — the registered ValidArgsFunction through loopbackSessions and its HTTP client, with only the
// base URL redirected — so this is what binds completionTimeout to the production read, and the only
// place the silence guarantee can fail: a completion request speaks on the PROCESS stdout the shell
// parses, which cobra's cmd.SetOut/SetErr writers are not.
func TestCompletionAgainstHungDaemonIsBoundedAndSilent(t *testing.T) {
	hang := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, _ *http.Request) { <-hang }))
	defer func() { close(hang); srv.Close() }()

	orig := sessionCandidates
	t.Cleanup(func() { sessionCandidates = orig })
	sessionCandidates = func() ([]contracts.SessionView, bool) { return loopbackSessions(srv.URL) }

	cmd, complete := sessionVerb(t, "attach")
	var (
		got       []string
		directive cobra.ShellCompDirective
		elapsed   time.Duration
	)
	stdout, stderr := captureProcessStreams(t, func() {
		start := time.Now()
		got, directive = complete(cmd, nil, "")
		elapsed = time.Since(start)
	})

	// Well above completionTimeout, well below the shared client's 10s total: only the per-call bound
	// can end this read inside it.
	if elapsed > 2*time.Second {
		t.Errorf("the TAB press took %v against a hung daemon; the read is not carrying completionTimeout (%v) but the shared client's 10s total", elapsed, completionTimeout)
	}
	if len(got) != 0 {
		t.Errorf("hung-daemon candidates = %q, want none", got)
	}
	if directive != cobra.ShellCompDirectiveDefault {
		t.Errorf("hung-daemon directive = %v, want Default (the shell falls back to filename completion)", directive)
	}
	if stdout != "" || stderr != "" {
		t.Errorf("the completion path wrote stdout=%q stderr=%q; a TAB press must write nothing to either", stdout, stderr)
	}
}

// The cexec completion fixture: three tool sidecars, deliberately NOT in sorted order in the file, so
// the assertion pins the sort rather than the JSON's key order. `postgres` is absent on purpose — a
// service sidecar has no activation entry and is therefore never offered.
const cexecActivationFixture = `{"kaniko":{"execSocket":"/run/kaniko.sock","shell":"sh"},` +
	`"frontend":{"execSocket":"/run/frontend.sock"},"go":{"execSocket":"/run/go.sock"}}`

// stubActivation points cexecDeps at a fixture activation file (ok=false is the absent/unreadable
// case) and reports how many times the completion path actually read it.
func stubActivation(t *testing.T, data string, ok bool) *int {
	t.Helper()
	orig := cexecDeps
	t.Cleanup(func() { cexecDeps = orig })

	calls := 0
	cexecDeps = func() cexec.Deps {
		return cexec.Deps{Activation: func() ([]byte, bool) { calls++; return []byte(data), ok }}
	}
	return &calls
}

// The project completion fixture: `projects:` file order is root, worker, manual — not alphabetical,
// so the assertion pins that completion offers file order like every other `kc project` reader.
const projectManifestFixture = `
projects:
  root:
    test: echo root
  worker:
    test: echo worker
  manual:
    test: echo manual
`

// stubProjectManifest points projectDeps at a fixture `.kubecoder/project.yaml` (ok=false is the
// absent-file case).
func stubProjectManifest(t *testing.T, data string, ok bool) {
	t.Helper()
	orig := projectDeps
	t.Cleanup(func() { projectDeps = orig })

	projectDeps = func() projectcli.Deps {
		return projectcli.Deps{Source: func() ([]byte, bool) { return []byte(data), ok }}
	}
}

// projectFlagCompletion returns the `--project` completion function registered on the named execution
// verb, failing the test if the verb carries none.
func projectFlagCompletion(t *testing.T, verb string) (*cobra.Command, cobra.CompletionFunc) {
	t.Helper()
	cmd := findCmd(t, findCmd(t, newRootCmd(), "project"), verb)
	fn, ok := cmd.GetFlagCompletionFunc("project")
	if !ok {
		t.Fatalf("project %s carries no --project completion", verb)
	}
	return cmd, fn
}

// R4/R9: `kc cexec` offers the tool sidecars this pod runs — the activation map's keys, sorted — and
// suppresses filename completion once it has them.
func TestCexecCompletionOffersToolSidecars(t *testing.T) {
	stubActivation(t, cexecActivationFixture, true)
	cmd := findCmd(t, newRootCmd(), "cexec")
	if cmd.ValidArgsFunction == nil {
		t.Fatal("cexec carries no ValidArgsFunction; its <container> positional must complete")
	}

	got, directive := cmd.ValidArgsFunction(cmd, nil, "")
	if want := []string{"frontend", "go", "kaniko"}; !equalSlice(got, want) {
		t.Errorf("cexec candidates = %q, want %q (the activation map's keys, sorted)", got, want)
	}
	if directive != cobra.ShellCompDirectiveNoFileComp {
		t.Errorf("directive = %v, want NoFileComp (containers were offered; filenames must not be)", directive)
	}

	// The grammar takes -t/-T/-s BEFORE the container, and DisableFlagParsing means they arrive here
	// unstripped: a leading flag must not be mistaken for the container.
	if got, _ := cmd.ValidArgsFunction(cmd, []string{"-t"}, ""); !equalSlice(got, []string{"frontend", "go", "kaniko"}) {
		t.Errorf("cexec candidates after a leading flag = %q, want the containers still offered", got)
	}
}

// Containers are offered for the FIRST positional only: past it the argv is the remote program, which
// nothing in this pod can enumerate — and the guard short-circuits before the file is read.
func TestCexecCompletionOffersFirstPositionalOnly(t *testing.T) {
	calls := stubActivation(t, cexecActivationFixture, true)
	cmd := findCmd(t, newRootCmd(), "cexec")

	got, directive := cmd.ValidArgsFunction(cmd, []string{"-t", "frontend"}, "")
	if len(got) != 0 {
		t.Errorf("candidates past the container = %q, want none", got)
	}
	if directive != cobra.ShellCompDirectiveNoFileComp {
		t.Errorf("directive past the container = %v, want NoFileComp", directive)
	}
	if *calls != 0 {
		t.Errorf("the activation file was read %d times past the container, want 0", *calls)
	}
}

// An absent, unreadable or malformed activation file yields no candidates, the DEFAULT directive, and
// nothing on the streams the shell parses.
func TestCexecCompletionUnreadableActivationIsSilent(t *testing.T) {
	for name, fixture := range map[string]struct {
		data string
		ok   bool
	}{
		"absent":    {"", false},
		"malformed": {"not json", true},
		"empty":     {"", true},
	} {
		t.Run(name, func(t *testing.T) {
			stubActivation(t, fixture.data, fixture.ok)
			cmd := findCmd(t, newRootCmd(), "cexec")

			var (
				got       []string
				directive cobra.ShellCompDirective
			)
			stdout, stderr := captureProcessStreams(t, func() {
				got, directive = cmd.ValidArgsFunction(cmd, nil, "")
			})
			if len(got) != 0 {
				t.Errorf("candidates = %q, want none", got)
			}
			if directive != cobra.ShellCompDirectiveDefault {
				t.Errorf("directive = %v, want Default (the shell falls back to filename completion)", directive)
			}
			if stdout != "" || stderr != "" {
				t.Errorf("wrote stdout=%q stderr=%q; a failed completion must write nothing", stdout, stderr)
			}
		})
	}
}

// Ruling Q3: the candidate list is a HINT, not validation. A service sidecar has no activation entry,
// so completion never offers it — and `kc cexec` still hands its name to the entrypoint verbatim,
// exactly as it did before completion existed.
func TestCexecCompletionIsNotValidation(t *testing.T) {
	stubActivation(t, cexecActivationFixture, true)
	cmd := findCmd(t, newRootCmd(), "cexec")
	if got, _ := cmd.ValidArgsFunction(cmd, nil, ""); slices.Contains(got, "postgres") {
		t.Fatalf("candidates = %q; the fixture has no postgres entry, so it must not be offered", got)
	}
	if len(cmd.ValidArgs) != 0 {
		t.Errorf("cexec declares ValidArgs %q; completion must never become the accepted-name list", cmd.ValidArgs)
	}

	origRun := cexecRun
	t.Cleanup(func() { cexecRun = origRun })
	var got []string
	cexecRun = func(_ cexec.Deps, argv []string) int { got = argv; return 0 }

	runCLI(t, []string{"cexec", "postgres", "psql"})
	if want := []string{"postgres", "psql"}; !equalSlice(got, want) {
		t.Errorf("cexec entrypoint received %#v, want %#v (an un-offered name still runs)", got, want)
	}
}

// R7: all four execution verbs complete `--project` from the local manifest, in file order. One
// registration on the shared factory covers the four.
func TestProjectVerbsCompleteComponentNames(t *testing.T) {
	for _, verb := range []string{"setup", "build", "test", "lint"} {
		t.Run(verb, func(t *testing.T) {
			stubProjectManifest(t, projectManifestFixture, true)
			cmd, complete := projectFlagCompletion(t, verb)

			got, directive := complete(cmd, nil, "")
			if want := []string{"root", "worker", "manual"}; !equalSlice(got, want) {
				t.Errorf("--project candidates = %q, want %q (file order)", got, want)
			}
			if directive != cobra.ShellCompDirectiveNoFileComp {
				t.Errorf("directive = %v, want NoFileComp", directive)
			}
			for _, c := range got {
				if strings.Contains(c, "\t") {
					t.Errorf("candidate %q carries a description; only attach labels its rows", c)
				}
			}
		})
	}
}

// The two introspection verbs take no `--project`, so they register no completion for one.
func TestProjectIntrospectionVerbsHaveNoProjectCompletion(t *testing.T) {
	project := findCmd(t, newRootCmd(), "project")
	for _, verb := range []string{"list", "info"} {
		if _, ok := findCmd(t, project, verb).GetFlagCompletionFunc("project"); ok {
			t.Errorf("project %s takes no --project; it must register no completion for one", verb)
		}
	}
}

// `--project` is a StringSlice, so cobra hands over the whole untokenised word and the shell then
// prefix-matches against it: every candidate must repeat the commas already typed, and a name already
// in the word is not offered again.
func TestProjectCompletionCompletesCommaList(t *testing.T) {
	cases := []struct {
		toComplete string
		want       []string
	}{
		{"", []string{"root", "worker", "manual"}},
		{"wor", []string{"root", "worker", "manual"}},
		{"root,", []string{"root,worker", "root,manual"}},
		{"root,wor", []string{"root,worker", "root,manual"}},
		{"root,worker,", []string{"root,worker,manual"}},
	}
	for _, c := range cases {
		t.Run(c.toComplete, func(t *testing.T) {
			stubProjectManifest(t, projectManifestFixture, true)
			cmd, complete := projectFlagCompletion(t, "test")

			if got, _ := complete(cmd, nil, c.toComplete); !equalSlice(got, c.want) {
				t.Errorf("--project %q candidates = %q, want %q", c.toComplete, got, c.want)
			}
		})
	}
}

// An absent or unparseable manifest yields no candidates, the DEFAULT directive, and nothing on the
// streams the shell parses.
func TestProjectCompletionUnreadableManifestIsSilent(t *testing.T) {
	for name, fixture := range map[string]struct {
		data string
		ok   bool
	}{
		"absent":    {"", false},
		"malformed": {"projects: [not, a, map]\n", true},
		"unknown key": {`
projects:
  root:
    nope: x
`, true},
	} {
		t.Run(name, func(t *testing.T) {
			stubProjectManifest(t, fixture.data, fixture.ok)
			cmd, complete := projectFlagCompletion(t, "build")

			var (
				got       []string
				directive cobra.ShellCompDirective
			)
			stdout, stderr := captureProcessStreams(t, func() {
				got, directive = complete(cmd, nil, "")
			})
			if len(got) != 0 {
				t.Errorf("candidates = %q, want none", got)
			}
			if directive != cobra.ShellCompDirectiveDefault {
				t.Errorf("directive = %v, want Default (the shell falls back to filename completion)", directive)
			}
			if stdout != "" || stderr != "" {
				t.Errorf("wrote stdout=%q stderr=%q; a failed completion must write nothing", stdout, stderr)
			}
		})
	}
}

// outputCarrierCommands sweeps a built tree for every command that can be handed an `--output` value,
// by the same definition the accepted-value guard uses (cli_output_test.go). Completion follows
// validation here: a sixth carrier owes both.
func outputCarrierCommands(root *cobra.Command) []*cobra.Command {
	var found []*cobra.Command
	var walk func(*cobra.Command)
	walk = func(cmd *cobra.Command) {
		if carriesOutput(cmd) {
			found = append(found, cmd)
		}
		for _, sub := range cmd.Commands() {
			walk(sub)
		}
	}
	walk(root)
	return found
}

// envSyncModeCompletion returns `kc env sync`'s `--mode` completion function.
func envSyncModeCompletion(t *testing.T) (*cobra.Command, cobra.CompletionFunc) {
	t.Helper()
	cmd := findCmd(t, findCmd(t, newRootCmd(), "env"), "sync")
	fn, ok := cmd.GetFlagCompletionFunc("mode")
	if !ok {
		t.Fatal("env sync carries no --mode completion")
	}
	return cmd, fn
}

// R7: EVERY command carrying `--output` completes it, and they all offer the same closed pair. The
// sweep is what makes that a convention rather than five edits — a carrier that registers the flag
// without the completion cannot pass unnoticed.
func TestEveryOutputCarrierCompletesItsValues(t *testing.T) {
	carriers := outputCarrierCommands(newRootCmd())
	if len(carriers) != len(outputCarriers()) {
		t.Fatalf("the sweep found %d --output carriers, the accepted-value table lists %d", len(carriers), len(outputCarriers()))
	}
	for _, cmd := range carriers {
		complete, ok := cmd.GetFlagCompletionFunc("output")
		if !ok {
			t.Errorf("`%s` carries --output but completes no value for it", cmd.CommandPath())
			continue
		}
		got, directive := complete(cmd, nil, "")
		if want := []string{"human", "json"}; !equalSlice(got, want) {
			t.Errorf("`%s` --output candidates = %q, want %q", cmd.CommandPath(), got, want)
		}
		if directive != cobra.ShellCompDirectiveNoFileComp {
			t.Errorf("`%s` --output directive = %v, want NoFileComp (a filename is never an output format)", cmd.CommandPath(), directive)
		}
		for _, c := range got {
			if strings.Contains(c, "\t") {
				t.Errorf("`%s` candidate %q carries a description; only attach labels its rows", cmd.CommandPath(), c)
			}
		}
	}
}

// What is offered is what the flag ACCEPTS: every candidate runs green through the real
// checkOutputValue at every carrier. Offer and validation read one source, so this is the assertion
// that they cannot drift — a candidate the flag would reject with exit 2 is the failure it catches.
func TestOutputCandidatesAreAcceptedValues(t *testing.T) {
	list := findCmd(t, findCmd(t, newRootCmd(), "session"), "list")
	complete, ok := list.GetFlagCompletionFunc("output")
	if !ok {
		t.Fatal("session list carries no --output completion")
	}
	candidates, _ := complete(list, nil, "")
	if len(candidates) == 0 {
		t.Fatal("no --output candidates offered; there is nothing to check against the validator")
	}

	for _, c := range outputCarriers() {
		for _, value := range candidates {
			t.Run(c.path+" "+value, func(t *testing.T) {
				rec := c.stub(t)

				argv := append(append([]string{}, c.argv...), "--output="+value)
				code, stdout, stderr := runCLI(t, argv)

				if code != 0 {
					t.Fatalf("%v exit = %d, want 0 — completion must never offer a value the flag rejects", argv, code)
				}
				if rec.calls != 1 {
					t.Errorf("%v ran its action seam %d times, want 1", argv, rec.calls)
				}
				if stdout != "" || stderr != "" {
					t.Errorf("%v printed on an offered value (out=%q err=%q)", argv, stdout, stderr)
				}
			})
		}
	}
}

// R7: `kc env sync --mode` offers ALL THREE modes — not the default alone, not a subset — bare, with
// filenames suppressed.
func TestEnvSyncCompletesEveryMode(t *testing.T) {
	cmd, complete := envSyncModeCompletion(t)

	got, directive := complete(cmd, nil, "")
	if want := []string{"safe-sync", "partial-sync", "full-sync"}; !equalSlice(got, want) {
		t.Errorf("--mode candidates = %q, want %q (all three, in synccli's order)", got, want)
	}
	if directive != cobra.ShellCompDirectiveNoFileComp {
		t.Errorf("--mode directive = %v, want NoFileComp (a filename is never a sync mode)", directive)
	}
	for _, c := range got {
		if strings.Contains(c, "\t") {
			t.Errorf("candidate %q carries a description; only attach labels its rows", c)
		}
	}
}

// Every offered mode is one `env sync` accepts: it reaches the seam verbatim rather than the inline
// switch's exit-2 rejection.
func TestModeCandidatesAreAcceptedValues(t *testing.T) {
	cmd, complete := envSyncModeCompletion(t)
	candidates, _ := complete(cmd, nil, "")
	if len(candidates) == 0 {
		t.Fatal("no --mode candidates offered; there is nothing to check against the validator")
	}

	for _, value := range candidates {
		t.Run(value, func(t *testing.T) {
			orig := envSync
			t.Cleanup(func() { envSync = orig })
			calls, gotMode := 0, ""
			envSync = func(_ synccli.Deps, mode string) int { calls++; gotMode = mode; return 0 }

			code, stdout, stderr := runCLI(t, []string{"env", "sync", "--mode=" + value})
			if code != 0 {
				t.Fatalf("env sync --mode=%s exit = %d, want 0 — completion must never offer a value the flag rejects", value, code)
			}
			if calls != 1 || gotMode != value {
				t.Errorf("env sync --mode=%s reached the seam %d times with %q, want once with the value verbatim", value, calls, gotMode)
			}
			if stdout != "" || stderr != "" {
				t.Errorf("env sync --mode=%s printed (out=%q err=%q)", value, stdout, stderr)
			}
		})
	}
}

// A closed value set is handed back whole, unfiltered by the word already typed — cobra passes the
// list straight through and the generated shell script is what matches it, exactly as at the three
// dynamic targets.
func TestStaticCompletionIgnoresTypedWord(t *testing.T) {
	list := findCmd(t, findCmd(t, newRootCmd(), "session"), "list")
	completeOutput, ok := list.GetFlagCompletionFunc("output")
	if !ok {
		t.Fatal("session list carries no --output completion")
	}
	if got, _ := completeOutput(list, nil, "j"); !equalSlice(got, []string{"human", "json"}) {
		t.Errorf("--output candidates after `j` = %q, want the whole set", got)
	}

	sync, completeMode := envSyncModeCompletion(t)
	if got, _ := completeMode(sync, nil, "full"); !equalSlice(got, []string{"safe-sync", "partial-sync", "full-sync"}) {
		t.Errorf("--mode candidates after `full` = %q, want the whole set", got)
	}
}

// --- The feature as a whole: enabling it, and reaching it through the argv0-dispatch binary ---

// R1: `source <(kc completion bash)` is how the operator enables completion, and it works because the
// generated script registers against the literal name `kc` — exactly the name the on-PATH symlink
// carries (/opt/kubecoder/bin/kc -> worker, D125). The script asks the program back for candidates as
// ${words[0]}, the name the user typed, so the request re-enters through that same symlink; nothing in
// it names the `worker` binary the symlink points at.
func TestCompletionBashScriptRegistersAgainstKc(t *testing.T) {
	code, script, stderr := runCLI(t, []string{"completion", "bash"})
	if code != 0 {
		t.Fatalf("kc completion bash exit = %d (stderr %q), want 0", code, stderr)
	}
	for _, want := range []string{
		"complete -o default -F __start_kc kc",
		"${words[0]} " + cobra.ShellCompRequestCmd,
	} {
		if !strings.Contains(script, want) {
			t.Errorf("the generated script carries no %q; got:\n%s", want, script)
		}
	}
	if strings.Contains(script, "__start_worker") {
		t.Error("the generated script registers against `worker`; it must register against `kc`, the name that is on PATH")
	}
}

// R15: a completion request resolves through the argv0-dispatch binary model (D125). It arrives the
// way the generated script delivers it — a `kc`-basenamed argv[0], the whole line in argv — and the
// candidates must land on the PROCESS stdout the script reads back, with nothing else on it. Exit 0
// alone proves nothing here: a root help render exits 0 too. The target is `--mode`, whose candidates
// are compiled in, so the assertion reaches no daemon and no file.
func TestCompletionResolvesThroughArgv0Dispatch(t *testing.T) {
	argv := []string{"/opt/kubecoder/bin/kc", cobra.ShellCompRequestCmd, "env", "sync", "--mode", ""}
	var (
		code   int
		exited bool
	)
	stdout, stderr := captureProcessStreams(t, func() { code, exited, _ = dispatchWithSeams(t, argv) })

	if !exited || code != 0 {
		t.Fatalf("dispatch(%v) exited=%v exit=%d, want a clean exit 0", argv, exited, code)
	}
	want := []string{"safe-sync", "partial-sync", "full-sync", fmt.Sprintf(":%d", cobra.ShellCompDirectiveNoFileComp)}
	if got := strings.Split(strings.TrimSuffix(stdout, "\n"), "\n"); !equalSlice(got, want) {
		t.Errorf("stdout = %q, want exactly %q (the candidates, then cobra's directive line, and nothing else)", got, want)
	}
	if strings.Contains(stderr, "Usage:") {
		t.Errorf("the request was rejected with a usage block rather than resolved:\n%s", stderr)
	}
}

// captureProcessStreams runs fn with the process-global os.Stdout/os.Stderr redirected to pipes and
// returns what fn wrote to each. Swapping those globals is safe only because this package's tests run
// serially — no test here calls t.Parallel(), the same premise runDispatch's redirect rests on.
func captureProcessStreams(t *testing.T, fn func()) (string, string) {
	t.Helper()
	outR, outW := pipePair(t)
	errR, errW := pipePair(t)

	origOut, origErr := os.Stdout, os.Stderr
	os.Stdout, os.Stderr = outW, errW
	defer func() { os.Stdout, os.Stderr = origOut, origErr }()

	fn()

	os.Stdout, os.Stderr = origOut, origErr
	_ = outW.Close()
	_ = errW.Close()
	out, _ := io.ReadAll(outR)
	errb, _ := io.ReadAll(errR)
	_ = outR.Close()
	_ = errR.Close()
	return string(out), string(errb)
}

func pipePair(t *testing.T) (*os.File, *os.File) {
	t.Helper()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatalf("os.Pipe: %v", err)
	}
	return r, w
}
