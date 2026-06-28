package cexec

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"os"
	"reflect"
	"sort"
	"strings"
	"sync"
	"syscall"
	"testing"
)

// --- fakes ---

// fakeExitErr is a test CodeExitError: a remote non-zero whose ExitStatus is propagated verbatim.
type fakeExitErr struct{ code int }

func (e fakeExitErr) Error() string {
	return fmt.Sprintf("command terminated with exit code %d", e.code)
}
func (e fakeExitErr) ExitStatus() int { return e.code }

// recordedExec captures the plan + streams the seam was asked to attach and returns a canned
// result. cancelCalls records how many times Run cancelled the stream ctx (A7).
type recordedExec struct {
	plan      ExecPlan
	stdin     io.Reader
	called    bool
	ret       error
	ctxAtCall context.Context
}

func (r *recordedExec) run(ctx context.Context, plan ExecPlan, stdin io.Reader, _, _ io.Writer) error {
	r.called = true
	r.plan = plan
	r.stdin = stdin
	r.ctxAtCall = ctx
	return r.ret
}

// baseDeps builds a Deps wired with passing discovery seams + a recording exec seam and
// bytes.Buffer sinks. Override individual seams in the test after the call.
func baseDeps(rec *recordedExec) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	d := Deps{
		Stdin:     strings.NewReader(""),
		Out:       &out,
		Err:       &errb,
		Term:      func() TermState { return TermState{} },
		Env:       map[string]string{},
		Pwd:       "/work/proj",
		Home:      "/home/coder",
		PodName:   func() (string, error) { return "kc-pod", nil },
		Namespace: func() (string, error) { return "kubecoder-prd", nil },
		ConfigOK:  func() error { return nil },
		Exec:      rec.run,
	}
	return d, &out, &errb
}

// --- TS-02: PTY decision matrix ---

func TestDecidePTY(t *testing.T) {
	cases := []struct {
		name        string
		force       *bool
		term        TermState
		scriptStdin bool
		want        bool
	}{
		// TS-02-01..03: default = PTY iff BOTH TTYs.
		{"default both TTY", nil, TermState{StdinTTY: true, StdoutTTY: true}, false, true},
		{"default stdout piped", nil, TermState{StdinTTY: true, StdoutTTY: false}, false, false},
		{"default stdin piped", nil, TermState{StdinTTY: false, StdoutTTY: true}, false, false},
		{"default neither TTY", nil, TermState{}, false, false},
		// TS-02-04: -t forces on even with no TTYs.
		{"-t forces on, no TTY", boolPtr(true), TermState{}, false, true},
		// TS-02-05: -T forces off even with both TTYs.
		{"-T forces off, both TTY", boolPtr(false), TermState{StdinTTY: true, StdoutTTY: true}, false, false},
		// TS-02-06: -s forces off regardless (stdin is the script).
		{"-s forces off, both TTY", nil, TermState{StdinTTY: true, StdoutTTY: true}, true, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := decidePTY(c.force, c.term, c.scriptStdin); got != c.want {
				t.Errorf("decidePTY(%v, %+v, scriptStdin=%v) = %v, want %v",
					fmtPtr(c.force), c.term, c.scriptStdin, got, c.want)
			}
		})
	}
}

// TS-02-07: the resolved plan's TTY tracks the PTY decision exactly (the testable V15 raw-mode
// gate — raw mode is entered iff plan.TTY).
func TestPlanTTYTracksPTYDecision(t *testing.T) {
	// Interactive (both TTYs, no force, no -s) -> TTY true.
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Term = func() TermState { return TermState{StdinTTY: true, StdoutTTY: true} }
	if code := Run(d, []string{"esp-idf", "bash"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if !rec.plan.TTY {
		t.Errorf("interactive session: plan.TTY = false, want true (raw mode would be entered)")
	}

	// Piped (no TTY) -> TTY false -> raw mode NOT entered.
	rec2 := &recordedExec{}
	d2, _, _ := baseDeps(rec2)
	d2.Term = func() TermState { return TermState{} }
	if code := Run(d2, []string{"esp-idf", "bash"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if rec2.plan.TTY {
		t.Errorf("piped session: plan.TTY = true, want false (no raw mode)")
	}
}

// --- TS-03: cwd mirroring ---

func TestDecideCwd(t *testing.T) {
	cases := []struct {
		name       string
		pwd        string
		home       string
		wantTarget string
		wantWarn   bool
	}{
		{"under /work", "/work/proj", "/home/coder", "/work/proj", false},          // TS-03-01
		{"under home", "/home/coder/sub", "/home/coder", "/home/coder/sub", false}, // TS-03-02
		{"home itself", "/home/coder", "/home/coder", "/home/coder", false},
		{"work root itself", "/work", "/home/coder", "/work", false},
		// TS-03-03: a dev-container-only path falls back to home with a warning.
		{"dev-only path", "/usr/local/share", "/home/coder", "/home/coder", true},
		{"prefix lookalike not under home", "/home/coder-evil", "/home/coder", "/home/coder", true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			target, warn := decideCwd(c.pwd, c.home, "esp-idf")
			if target != c.wantTarget {
				t.Errorf("target = %q, want %q", target, c.wantTarget)
			}
			if (warn != "") != c.wantWarn {
				t.Errorf("warn = %q, wantWarn = %v", warn, c.wantWarn)
			}
		})
	}
}

// TS-03-01: the assembled command body cd's to the mirrored cwd before the joined command.
func TestBodyMirrorsCwd(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	body := bodyOf(t, rec.plan)
	// The cd target is single-quoted (injection guard); the join is otherwise verbatim.
	if body != "cd '/work/proj' && idf.py build" {
		t.Errorf("body = %q, want %q", body, "cd '/work/proj' && idf.py build")
	}
}

// TS-03-03: a dev-only cwd warns on stderr and runs from home, command still composes.
func TestBodyDevOnlyCwdWarns(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Pwd = "/usr/local/share"
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	body := bodyOf(t, rec.plan)
	if body != "cd '/home/coder' && ls" {
		t.Errorf("body = %q, want it to run from home", body)
	}
	if !strings.Contains(errb.String(), "/usr/local/share") || !strings.Contains(errb.String(), "running from /home/coder") {
		t.Errorf("stderr = %q, want a cwd-fallback warning", errb.String())
	}
}

// A cwd containing shell metacharacters is single-quote-escaped so it cannot break out of the
// `cd` and inject a command into the bash -lc body (security/R5/D031). os.Getwd() returns such a
// path verbatim for a hostile directory name; quoting it is the guard.
func TestBodyEscapesMetacharacterCwd(t *testing.T) {
	// A directory name carrying every dangerous shell metacharacter, under /work (so it is
	// mirrored verbatim, not the home fallback). A newline is included to defeat naive line splits.
	evil := "/work/proj; rm -rf ~ #$(id)&`whoami`\nls"
	for _, form := range []struct {
		name string
		argv []string
		want string // the exact prefix the body must carry (cd to the quoted target)
	}{
		{"command form", []string{"esp-idf", "idf.py", "build"}, "cd '" + escSingle(evil) + "' && idf.py build"},
		{"script form", []string{"esp-idf", "-s"}, "cd '" + escSingle(evil) + "'\n"},
	} {
		t.Run(form.name, func(t *testing.T) {
			rec := &recordedExec{}
			d, _, _ := baseDeps(rec)
			d.Pwd = evil
			d.Stdin = strings.NewReader("echo scripted\n")
			if code := Run(d, form.argv); code != 0 {
				t.Fatalf("Run = %d, want 0", code)
			}
			body := bodyOf(t, rec.plan)
			if !strings.HasPrefix(body, form.want) {
				t.Fatalf("body = %q\nwant prefix %q", body, form.want)
			}
			// Falsifiable: the metacharacters must be INSIDE the single-quoted cd target, never as
			// bare shell. The `cd` operand is one single-quoted word, so the only place the literal
			// `; rm -rf` appears is between the opening quote and its matching close — i.e. the raw
			// `cd /work/proj; rm` sequence (unquoted) must NOT appear.
			if strings.Contains(body, "cd /work/proj;") || strings.Contains(body, "cd /work/proj ") {
				t.Errorf("body = %q leaks an UNQUOTED cd target — shell injection", body)
			}
			// The `cd` must be the only top-level statement before `&&`/the script: a `\n`, bare
			// `;`, or `$(`/backtick that escaped the quote would be outside the quoted operand.
			afterCd := body[len("cd '"):]
			closeIdx := indexUnescapedQuote(afterCd)
			if closeIdx < 0 {
				t.Fatalf("body = %q has no closing single quote on the cd target", body)
			}
			// Everything that follows the closing quote must begin with the legitimate joiner.
			tail := afterCd[closeIdx+1:]
			if !strings.HasPrefix(tail, " && ") && !strings.HasPrefix(tail, "\n") {
				t.Errorf("body tail after the quoted cd = %q, want a clean joiner (no injected shell)", tail)
			}
		})
	}
}

// TS-01-02 / WK-01: cexec c idf.py build == cexec c 'idf.py build' (verbatim space-join).
func TestArgJoinEquivalence(t *testing.T) {
	rec1 := &recordedExec{}
	d1, _, _ := baseDeps(rec1)
	if code := Run(d1, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("multi-arg Run = %d, want 0", code)
	}

	rec2 := &recordedExec{}
	d2, _, _ := baseDeps(rec2)
	if code := Run(d2, []string{"esp-idf", "idf.py build"}); code != 0 {
		t.Fatalf("single-string Run = %d, want 0", code)
	}

	if bodyOf(t, rec1.plan) != bodyOf(t, rec2.plan) {
		t.Errorf("multi-arg body %q != single-string body %q", bodyOf(t, rec1.plan), bodyOf(t, rec2.plan))
	}
}

// --- TS-03-04 + -s: the -s script form reads stdin, cwd-mirrors, and does not attach stdin ---

func TestScriptStdinForm(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	d.Stdin = strings.NewReader("echo hello\nidf.py build\n")
	if code := Run(d, []string{"esp-idf", "-s"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	body := bodyOf(t, rec.plan)
	// cwd-mirroring still applies (A3): the body cd's to /work/proj (single-quoted) before the
	// script lines.
	if !strings.HasPrefix(body, "cd '/work/proj'\n") {
		t.Errorf("body = %q, want it to start by cd'ing to the mirrored cwd", body)
	}
	if !strings.Contains(body, "echo hello\nidf.py build\n") {
		t.Errorf("body = %q, want the stdin script embedded", body)
	}
	// stdin is NOT attached to the stream — it was already consumed into the body.
	if rec.plan.Stdin {
		t.Errorf("plan.Stdin = true, want false for the -s form (stdin already read)")
	}
	if rec.stdin != nil {
		t.Errorf("seam stdin = %v, want nil for the -s form", rec.stdin)
	}
}

// The command form DOES attach the local stdin to the stream (a piped command or a PTY).
func TestCommandFormAttachesStdin(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	if code := Run(d, []string{"esp-idf", "cat"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if !rec.plan.Stdin {
		t.Errorf("plan.Stdin = false, want true for the command form")
	}
	if rec.stdin == nil {
		t.Errorf("seam stdin = nil, want the attached local stdin for the command form")
	}
}

// --- TS-04: env allowlist (FALSIFIABLE — security-load-bearing) ---

func TestForwardEnvAllowlist(t *testing.T) {
	src := map[string]string{
		"TERM":                    "xterm",
		"COLORTERM":               "truecolor",
		"LANG":                    "en_US.UTF-8",
		"LC_ALL":                  "en_US.UTF-8",
		"LC_CTYPE":                "UTF-8",
		"KUBECODER_CONTROL_TOKEN": "secret",
		"KUBECODER_ENV_TOKEN":     "env-abc.s3cret",
		"GH_TOKEN":                "ghp_x",
		"PATH":                    "/bin",
		"FOO":                     "bar",
	}
	got := forwardEnv(src)

	want := []string{
		"COLORTERM=truecolor",
		"LANG=en_US.UTF-8",
		"LC_ALL=en_US.UTF-8",
		"LC_CTYPE=UTF-8",
		"TERM=xterm",
	}
	sort.Strings(got)
	// TS-04-01: the output is EXACTLY the four-pattern allowlist, nothing else.
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("forwardEnv = %v, want EXACTLY %v", got, want)
	}

	keys := keySet(got)
	// TS-04-02 / TS-04-03: the secrets are ABSENT (asserted explicitly — falsifiable).
	if keys["KUBECODER_CONTROL_TOKEN"] {
		t.Error("KUBECODER_CONTROL_TOKEN crossed the boundary — the control token must NEVER forward")
	}
	// TS-05-01 (WK-06): the self-action token (KUBECODER_ENV_TOKEN) must NEVER forward into an
	// author-supplied tool image — it stays off the curated allowlist by default.
	if keys["KUBECODER_ENV_TOKEN"] {
		t.Error("KUBECODER_ENV_TOKEN crossed the boundary — the self-action token must NEVER forward")
	}
	if keys["GH_TOKEN"] {
		t.Error("GH_TOKEN crossed the boundary — the projected GitHub secret must NEVER forward")
	}
	// TS-04-04: arbitrary non-allowlisted vars are excluded (excluding-everything-else is the rule).
	if keys["PATH"] || keys["FOO"] {
		t.Error("a non-allowlisted var crossed the boundary — the allowlist must exclude everything else")
	}
}

// TS-04-05: the LC_* prefix rule holds without TERM present.
func TestForwardEnvLCPrefixNoTerm(t *testing.T) {
	got := forwardEnv(map[string]string{
		"LC_TIME":     "C",
		"LC_MESSAGES": "C",
		"GH_TOKEN":    "ghp_x",
	})
	sort.Strings(got)
	want := []string{"LC_MESSAGES=C", "LC_TIME=C"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("forwardEnv = %v, want %v (LC_* prefix, no TERM)", got, want)
	}
}

// The resolved plan carries the curated allowlist (the security boundary reaches the seam intact).
func TestPlanEnvIsCurated(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Env = map[string]string{"TERM": "xterm", "GH_TOKEN": "ghp_x"}
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	for _, kv := range rec.plan.EnvVars {
		if strings.HasPrefix(kv, "GH_TOKEN=") {
			t.Fatalf("plan.EnvVars leaked a secret: %q", kv)
		}
	}
	if len(rec.plan.EnvVars) != 1 || rec.plan.EnvVars[0] != "TERM=xterm" {
		t.Errorf("plan.EnvVars = %v, want exactly [TERM=xterm]", rec.plan.EnvVars)
	}
}

// The curated env is exported INTO the bash -lc body (the exec subresource cannot set env vars),
// and a secret never appears in the body either (a second falsifiable check on the boundary).
func TestBodyExportsCuratedEnvOnly(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	d.Env = map[string]string{
		"TERM":                    "xterm",
		"LANG":                    "en_US.UTF-8",
		"GH_TOKEN":                "ghp_secret",
		"KUBECODER_CONTROL_TOKEN": "ctrl_secret",
	}
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	body := bodyOf(t, rec.plan)
	if !strings.HasPrefix(body, "export ") {
		t.Errorf("body = %q, want a leading curated export clause", body)
	}
	// the curated vars are exported (single-quoted), the cwd cd + command follow.
	if !strings.Contains(body, "TERM='xterm'") || !strings.Contains(body, "LANG='en_US.UTF-8'") {
		t.Errorf("body = %q, want the curated TERM/LANG exported", body)
	}
	if !strings.Contains(body, "cd '/work/proj' && idf.py build") {
		t.Errorf("body = %q, want the cwd + command after the exports", body)
	}
	// secrets must NEVER reach the remote body.
	if strings.Contains(body, "ghp_secret") || strings.Contains(body, "ctrl_secret") || strings.Contains(body, "GH_TOKEN") {
		t.Errorf("body = %q leaked a secret into the remote command", body)
	}
}

// exportPrefix single-quote-escapes a value with shell metacharacters so it is passed literally.
func TestExportPrefixEscapesValues(t *testing.T) {
	got := exportPrefix([]string{"LC_ALL=en US 'x'"})
	want := `export LC_ALL='en US '\''x'\'''; `
	if got != want {
		t.Errorf("exportPrefix = %q, want %q", got, want)
	}
	if exportPrefix(nil) != "" {
		t.Errorf("exportPrefix(nil) = %q, want empty", exportPrefix(nil))
	}
}

// A malicious env KEY (a non-POSIX name carrying shell metacharacters) is DROPPED by the
// allowlist, so it can never be written raw into an `export KEY=…` statement and inject a command.
// The malicious key shares the LC_ prefix to prove the prefix rule alone is insufficient — POSIX
// name validation is the guard (security/R5/D031).
func TestForwardEnvDropsMalformedKey(t *testing.T) {
	got := forwardEnv(map[string]string{
		"LC_ALL":           "C", // legitimate — kept
		"LC_x; echo PWNED": "v", // injects via the KEY — must be dropped
		"LC_a=b":           "v", // embedded '=' — malformed name, dropped
		"LC_ ":             "v", // space — malformed name, dropped
		"LC_$(id)":         "v", // command substitution in the name, dropped
		"TERM\nLC_y=pwn":   "v", // newline-injected key, dropped
		"2LC_BAD":          "v", // leading digit — not a POSIX name, dropped
	})
	want := []string{"LC_ALL=C"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("forwardEnv = %v, want EXACTLY %v (every malformed key dropped)", got, want)
	}
	// Falsifiable: assembling the export prefix from the curated set yields a body with no injected
	// command word — `echo PWNED` must not appear as bare shell anywhere.
	body := exportPrefix(got)
	if strings.Contains(body, "PWNED") || strings.Contains(body, "$(id)") || strings.Contains(body, "echo pwn") {
		t.Errorf("export prefix = %q leaked a malicious key fragment", body)
	}
	if body != "export LC_ALL='C'; " {
		t.Errorf("export prefix = %q, want exactly %q", body, "export LC_ALL='C'; ")
	}
}

// End-to-end: a malicious env key AND a metacharacter-bearing value both fail to inject into the
// assembled bash -lc body. The key is dropped; the value is single-quote-escaped.
func TestBodyNotInjectableViaEnv(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	d.Env = map[string]string{
		"LC_evil; echo PWNED": "x",                  // malicious KEY — dropped
		"LC_CTYPE":            "$(touch /tmp/pwn)`", // malicious VALUE — single-quote-escaped, kept
		"TERM":                "xterm",
	}
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	body := bodyOf(t, rec.plan)
	// The malicious key never reaches the body.
	if strings.Contains(body, "PWNED") {
		t.Errorf("body = %q leaked a malicious env KEY", body)
	}
	// The malicious value is present only as a literal, single-quoted operand of LC_CTYPE — it
	// must not appear as bare shell (`export LC_CTYPE='$(touch /tmp/pwn)`...`).
	if !strings.Contains(body, "LC_CTYPE='$(touch /tmp/pwn)`'") {
		t.Errorf("body = %q, want the metacharacter value single-quote-escaped under LC_CTYPE", body)
	}
	// Only the curated, POSIX-valid keys are exported.
	if !strings.Contains(body, "TERM='xterm'") {
		t.Errorf("body = %q, want TERM exported", body)
	}
}

// --- TS-05: exit-code / transport / setup error mapping ---

func TestExitMapping(t *testing.T) {
	cases := []struct {
		name     string
		ret      error
		wantCode int
		wantErr  string // substring required on stderr (empty = none required)
	}{
		{"success", nil, 0, ""},                                 // TS-05-01
		{"remote exit 1 passthrough", fakeExitErr{1}, 1, ""},    // TS-05-02
		{"remote exit 42 passthrough", fakeExitErr{42}, 42, ""}, // TS-05-03
		{"transport error -> 125 + distinguisher", fmt.Errorf("EOF"), exitTransport, "connection/stream failed"}, // TS-05-04
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			rec := &recordedExec{ret: c.ret}
			d, _, errb := baseDeps(rec)
			code := Run(d, []string{"esp-idf", "cmd"})
			if code != c.wantCode {
				t.Errorf("Run = %d, want %d", code, c.wantCode)
			}
			if c.wantErr != "" && !strings.Contains(errb.String(), c.wantErr) {
				t.Errorf("stderr = %q, want it to contain %q", errb.String(), c.wantErr)
			}
			if c.wantErr == "" && strings.Contains(errb.String(), "connection/stream failed") {
				t.Errorf("stderr = %q, must NOT inject a transport line for a non-transport result", errb.String())
			}
		})
	}
}

// TS-05-05: a missing POD_NAME is a setup error (255), and the exec seam is never called.
func TestSetupErrorMissingPodName(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.PodName = func() (string, error) { return "", nil }
	if code := Run(d, []string{"esp-idf", "ls"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d", code, exitSetup)
	}
	if rec.called {
		t.Error("exec seam was called despite a setup error")
	}
	if !strings.Contains(errb.String(), "POD_NAME not set") {
		t.Errorf("stderr = %q, want a POD_NAME message", errb.String())
	}
}

// TS-05-06: an InClusterConfig failure is a setup error (255).
func TestSetupErrorConfig(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.ConfigOK = func() error { return fmt.Errorf("no KUBERNETES_SERVICE_HOST") }
	if code := Run(d, []string{"esp-idf", "ls"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d", code, exitSetup)
	}
	if rec.called {
		t.Error("exec seam was called despite a config setup error")
	}
	if !strings.Contains(errb.String(), "not running in-cluster") {
		t.Errorf("stderr = %q, want a not-in-cluster message", errb.String())
	}
}

// TS-05-08: an empty or failing namespace read is a distinct setup error (255).
func TestSetupErrorNamespace(t *testing.T) {
	// empty namespace
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Namespace = func() (string, error) { return "", nil }
	if code := Run(d, []string{"esp-idf", "ls"}); code != exitSetup {
		t.Fatalf("empty-ns Run = %d, want %d", code, exitSetup)
	}
	if !strings.Contains(errb.String(), "service-account namespace") {
		t.Errorf("stderr = %q, want a namespace message", errb.String())
	}

	// failing namespace read
	rec2 := &recordedExec{}
	d2, _, errb2 := baseDeps(rec2)
	d2.Namespace = func() (string, error) { return "", fmt.Errorf("permission denied") }
	if code := Run(d2, []string{"esp-idf", "ls"}); code != exitSetup {
		t.Fatalf("ns-error Run = %d, want %d", code, exitSetup)
	}
	if rec2.called {
		t.Error("exec seam was called despite a namespace setup error")
	}
	if !strings.Contains(errb2.String(), "service-account namespace") {
		t.Errorf("stderr = %q, want a namespace message", errb2.String())
	}
}

// A usage error from parse maps to 255 and never reaches discovery or the exec seam.
func TestUsageErrorMapsTo255(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	if code := Run(d, []string{"esp-idf", "-s", "cmd"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d for the -s+command usage error", code, exitSetup)
	}
	if rec.called {
		t.Error("exec seam was called despite a usage error")
	}
	if errb.Len() == 0 {
		t.Error("usage error produced no stderr message")
	}
}

// TS-05-07: the stream context is cancelled on every exit path (A7). Run passes a cancelable ctx
// to the seam; after Run returns it must be Done (the deferred cancel fired).
func TestContextCancelledOnEveryExitPath(t *testing.T) {
	for _, ret := range []error{nil, fakeExitErr{1}, fmt.Errorf("transport")} {
		rec := &recordedExec{ret: ret}
		d, _, _ := baseDeps(rec)
		_ = Run(d, []string{"esp-idf", "cmd"})
		if rec.ctxAtCall == nil {
			t.Fatalf("ret=%v: exec seam was not called", ret)
		}
		select {
		case <-rec.ctxAtCall.Done():
			// good: Run's deferred cancel fired on this exit path.
		default:
			t.Errorf("ret=%v: stream ctx was NOT cancelled after Run returned (A7 leak)", ret)
		}
	}
}

// The resolved plan carries the discovered namespace/pod/container through to the seam.
func TestPlanDiscoveryFields(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if rec.plan.Namespace != "kubecoder-prd" || rec.plan.Pod != "kc-pod" || rec.plan.Container != "esp-idf" {
		t.Errorf("plan discovery = (ns %q, pod %q, container %q), want (kubecoder-prd, kc-pod, esp-idf)",
			rec.plan.Namespace, rec.plan.Pod, rec.plan.Container)
	}
	want := []string{"bash", "-lc", "cd '/work/proj' && ls"}
	if !reflect.DeepEqual(rec.plan.Command, want) {
		t.Errorf("plan.Command = %v, want %v", rec.plan.Command, want)
	}
}

// --- V15/A7: the signal→cleanup policy (hermetic — no real signal, terminal, or os.Exit) ---

// On a terminating signal the watcher runs cleanup EXACTLY ONCE (restore + cancel both invoked)
// and then the injected exit with that same signal. This is the testable half of the seam's
// signal guard; the real os/signal wiring + term.Restore + os.Exit stay LV-only in seams.go (A6).
func TestWatchTerminatingSignalCleansUpThenExits(t *testing.T) {
	sigCh := make(chan os.Signal, 1)
	done := make(chan struct{})

	var cleanupCalls int
	var exitCalls int
	var exitSig os.Signal
	cleanup := func() { cleanupCalls++ }
	exit := func(s os.Signal) { exitCalls++; exitSig = s }

	sigCh <- syscall.SIGTERM
	watchTerminatingSignal(sigCh, done, cleanup, exit)

	if cleanupCalls != 1 {
		t.Errorf("cleanup called %d times, want exactly 1 (restore + cancel) on the signal path", cleanupCalls)
	}
	if exitCalls != 1 {
		t.Errorf("exit called %d times, want exactly 1 after cleanup", exitCalls)
	}
	if exitSig != syscall.SIGTERM {
		t.Errorf("exit signal = %v, want SIGTERM (the received signal passes through)", exitSig)
	}
}

// The restore (terminal) and cancel (exec stream ctx) BOTH run before exit on the signal path —
// proven through a sync.Once-guarded cleanup matching the seam's wiring: a second signal cannot
// double-restore/double-cancel, and exit observes both already done.
func TestWatchTerminatingSignalRestoresAndCancelsOnce(t *testing.T) {
	sigCh := make(chan os.Signal, 1)
	done := make(chan struct{})

	var restored, cancelled, exited int
	var once sync.Once
	cleanup := func() { once.Do(func() { restored++; cancelled++ }) }
	exit := func(os.Signal) {
		// Both effects must already have run before exit.
		if restored != 1 || cancelled != 1 {
			t.Errorf("at exit: restored=%d cancelled=%d, want both exactly 1", restored, cancelled)
		}
		exited++
	}

	sigCh <- syscall.SIGINT
	watchTerminatingSignal(sigCh, done, cleanup, exit)

	// Re-running the once-guarded cleanup (as the deferred return-path would) must NOT double-fire.
	cleanup()
	if restored != 1 || cancelled != 1 {
		t.Errorf("after a redundant cleanup: restored=%d cancelled=%d, want both still 1 (idempotent)", restored, cancelled)
	}
	if exited != 1 {
		t.Errorf("exit called %d times, want exactly 1", exited)
	}
}

// When the session ends normally FIRST (done closes before any signal), the watcher returns
// without invoking cleanup or exit — the normal/error return path's deferred restore+cancel owns
// teardown, and the guard must not double-restore or call os.Exit.
func TestWatchTerminatingSignalDonePathSkipsCleanup(t *testing.T) {
	sigCh := make(chan os.Signal, 1)
	done := make(chan struct{})

	var cleanupCalls, exitCalls int
	cleanup := func() { cleanupCalls++ }
	exit := func(os.Signal) { exitCalls++ }

	close(done)
	watchTerminatingSignal(sigCh, done, cleanup, exit)

	if cleanupCalls != 0 {
		t.Errorf("cleanup called %d times on the done-first path, want 0", cleanupCalls)
	}
	if exitCalls != 0 {
		t.Errorf("exit called %d times on the done-first path, want 0", exitCalls)
	}
}

// --- helpers ---

// bodyOf extracts the `bash -lc` body (the third Command element) from a plan, failing if the
// command shape is wrong.
func bodyOf(t *testing.T, plan ExecPlan) string {
	t.Helper()
	if len(plan.Command) != 3 || plan.Command[0] != "bash" || plan.Command[1] != "-lc" {
		t.Fatalf("plan.Command = %v, want [bash -lc <body>]", plan.Command)
	}
	return plan.Command[2]
}

func keySet(kvs []string) map[string]bool {
	m := make(map[string]bool, len(kvs))
	for _, kv := range kvs {
		if i := strings.IndexByte(kv, '='); i >= 0 {
			m[kv[:i]] = true
		}
	}
	return m
}

// escSingle mirrors shellSingleQuote's interior escaping (each ' becomes '\”) WITHOUT the wrapping
// quotes — used by the cwd-injection test to build the expected single-quoted-operand interior.
func escSingle(s string) string {
	return strings.ReplaceAll(s, "'", `'\''`)
}

// indexUnescapedQuote returns the index of the first single quote that CLOSES a single-quoted
// shell word: a lone `'` that is not part of the POSIX `'\”` escape sequence. It scans the
// interior of a quoted operand (the text after the opening quote) and returns the offset of the
// real closing quote, or -1 if none is found.
func indexUnescapedQuote(s string) int {
	for i := 0; i < len(s); i++ {
		if s[i] != '\'' {
			continue
		}
		// A `'\''` escape appears as: close-quote, backslash, quote, open-quote. If the quote at i
		// is immediately followed by `\''`, it is the close of an escape pair, not the operand's
		// terminator — skip past the whole `'\''` sequence.
		if strings.HasPrefix(s[i:], `'\''`) {
			i += len(`'\''`) - 1
			continue
		}
		return i
	}
	return -1
}
