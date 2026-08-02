package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/spf13/cobra"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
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

// A failed loopback read is SILENT at every verb: no candidates, nothing written to any stream, and
// the DEFAULT directive so the shell keeps its own filename completion (never NoFileComp, never an
// error directive).
func TestCompletionFailureIsSilent(t *testing.T) {
	for _, verb := range []string{"attach", "send", "interrupt", "status", "end"} {
		t.Run(verb, func(t *testing.T) {
			stubSessionCandidates(t, nil, false)
			cmd, complete := sessionVerb(t, verb)
			var out, errb bytes.Buffer
			cmd.SetOut(&out)
			cmd.SetErr(&errb)

			got, directive := complete(cmd, nil, "")
			if len(got) != 0 {
				t.Errorf("%s candidates = %q on a failed read, want none", verb, got)
			}
			if directive != cobra.ShellCompDirectiveDefault {
				t.Errorf("%s directive = %v, want Default (the shell falls back to filename completion)", verb, directive)
			}
			if out.Len() != 0 || errb.Len() != 0 {
				t.Errorf("%s wrote stdout=%q stderr=%q on a failed read, want nothing on either", verb, out.String(), errb.String())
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

// The completion read carries its OWN bound rather than the shared client's 10s total — a TAB press
// must never hang the shell. The ruling's acceptable range is 200-500ms.
func TestCompletionTimeoutIsShort(t *testing.T) {
	if completionTimeout < 200*time.Millisecond || completionTimeout > 500*time.Millisecond {
		t.Errorf("completionTimeout = %v, want 200-500ms (a TAB press must not wait out a sick daemon)", completionTimeout)
	}
}
