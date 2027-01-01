package main

import (
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/sessioncli"
)

// stubList replaces the `session list` seam with a recorder returning the given code, so the
// registration/flag plumbing is proven without a real localhost client.
func stubList(t *testing.T, code int) *struct {
	calls int
	json  bool
} {
	t.Helper()
	orig := listSessions
	t.Cleanup(func() { listSessions = orig })

	rec := &struct {
		calls int
		json  bool
	}{}
	listSessions = func(_ sessioncli.ListDeps, jsonOutput bool) int {
		rec.calls++
		rec.json = jsonOutput
		return code
	}
	return rec
}

// CT-10: `kc session list` is registered under the `session` category and resolves.
func TestSessionListRegistered(t *testing.T) {
	session := findCmd(t, newRootCmd(), "session")
	list := findCmd(t, session, "list")

	if list.Short == "" {
		t.Error("session list must carry a Short (it shows in `kc session --help`)")
	}
	// Whole-env introspection: no positional, so NoArgs is what turns a stray arg into a usage error.
	if list.Args == nil {
		t.Error("session list must set Args: cobra.NoArgs")
	}
}

// `session list` carries --output and NOT the connect verbs' flags (it opens nothing).
func TestSessionListFlags(t *testing.T) {
	list := findCmd(t, findCmd(t, newRootCmd(), "session"), "list")

	if list.Flags().Lookup("output") == nil {
		t.Error("session list must carry --output")
	}
	for _, gone := range []string{"attach", "no-attach", "cwd"} {
		if list.Flags().Lookup(gone) != nil {
			t.Errorf("session list must NOT carry --%s (it is a read-only list; it opens nothing)", gone)
		}
	}
}

// The command routes to the seam and surfaces its exit code verbatim through the `exit` seam.
func TestSessionListRoutesSeam(t *testing.T) {
	rec := stubList(t, 7)

	code, _, _ := runCLI(t, []string{"session", "list"})
	if code != 7 {
		t.Fatalf("session list exit = %d, want the seam's 7", code)
	}
	if rec.calls != 1 {
		t.Fatalf("seam calls = %d, want 1", rec.calls)
	}
	if rec.json {
		t.Error("jsonOutput = true with no --output; want false (human by default)")
	}
}

// `--output=json` threads through as jsonOutput=true; `human` and the flag absent render human (the
// `kc project list` / `kc session status` convention: the flag is compared to "json"). Every OTHER
// value is rejected before the seam — TestUnrecognisedOutputValueRejected covers that at all five
// carriers.
func TestSessionListOutputFlagThreads(t *testing.T) {
	for _, c := range []struct {
		argv []string
		want bool
	}{
		{[]string{"session", "list", "--output=json"}, true},
		{[]string{"session", "list", "--output", "json"}, true},
		{[]string{"session", "list", "--output=human"}, false},
		{[]string{"session", "list"}, false},
	} {
		rec := stubList(t, 0)
		if code, _, _ := runCLI(t, c.argv); code != 0 {
			t.Fatalf("%v exit = %d, want 0", c.argv, code)
		}
		if rec.json != c.want {
			t.Errorf("%v → jsonOutput = %v, want %v", c.argv, rec.json, c.want)
		}
	}
}

// CT-12 / "no rejection is ever silent": a stray positional and an unknown flag are each a cobra
// usage error that PRINTS (error line + usage block) and exits 2 — and the seam never runs.
func TestSessionListUsageErrorsPrint(t *testing.T) {
	for _, c := range []struct {
		name    string
		argv    []string
		wantErr string
	}{
		{"stray positional", []string{"session", "list", "bogus"}, "unknown command"},
		{"unknown flag", []string{"session", "list", "--project", "x"}, "unknown flag"},
	} {
		t.Run(c.name, func(t *testing.T) {
			rec := stubList(t, 0)

			code, stdout, stderr := runCLI(t, c.argv)
			if code != 2 {
				t.Errorf("%v exit = %d, want 2 (a usage error)", c.argv, code)
			}
			if rec.calls != 0 {
				t.Errorf("the list seam ran on a rejected invocation (%v); it must be rejected before RunE", c.argv)
			}
			if !strings.Contains(stderr, c.wantErr) {
				t.Errorf("stderr = %q, want the error line naming %q", stderr, c.wantErr)
			}
			// The usage block goes through the root's OUT writer (distinct buffers under runCLI; both
			// are os.Stderr in production — see cli_usage_test.go's writer-routing note).
			if !strings.Contains(stdout, "Usage:") {
				t.Errorf("stdout = %q, want the usage block (no `kc` rejection is ever silent)", stdout)
			}
		})
	}
}
