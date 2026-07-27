package cexec

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"reflect"
	"sort"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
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

// recordedProbe captures the ProbeRequest the preflight seam was asked to run and returns a scripted
// stdout/err. ctxAtCall records the ctx the probe received (a child of Run's cancelable ctx) so the
// preflight-stop teardown path is testable (A7).
type recordedProbe struct {
	req       ProbeRequest
	called    bool
	out       string
	ret       error
	ctxAtCall context.Context
}

func (p *recordedProbe) run(ctx context.Context, req ProbeRequest) (string, error) {
	p.called = true
	p.req = req
	p.ctxAtCall = ctx
	return p.out, p.ret
}

// healthyProbe is the default Probe: every signal ok, so preflight passes and Run reaches the real
// exec. Existing Run-driven tests keep asserting against the REAL exec (recordedExec) unchanged.
func healthyProbe(context.Context, ProbeRequest) (string, error) {
	return "CEXEC_PF passwd ok\nCEXEC_PF home ok\nCEXEC_PF wrapper ok\n", nil
}

// absentActivation is the default Activation: the file is absent → no wrapper for anyone, so bodies
// stay byte-identical to today.
func absentActivation() ([]byte, bool) { return nil, false }

// baseDeps builds a Deps wired with passing discovery seams + a recording exec seam and
// bytes.Buffer sinks, plus a healthy default Probe and an absent default Activation so every
// Run-driven test still reaches the real Exec with an unchanged body. Override individual seams in
// the test after the call.
func baseDeps(rec *recordedExec) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	d := Deps{
		Stdin:      strings.NewReader(""),
		Out:        &out,
		Err:        &errb,
		Term:       func() TermState { return TermState{} },
		Env:        map[string]string{},
		Pwd:        "/work/proj",
		Home:       "/home/coder",
		PodName:    func() (string, error) { return "kc-pod", nil },
		Namespace:  func() (string, error) { return "kubecoder-prd", nil },
		ConfigOK:   func() error { return nil },
		Activation: absentActivation,
		Probe:      healthyProbe,
		Exec:       rec.run,
	}
	return d, &out, &errb
}

// activation is a test helper Activation seam returning the given object-form JSON map bytes with
// ok=true — the IC-02 per-tool object form ({shell, skipParityChecks, activationWrapper}). Well-formed
// cases marshal through activationEntry; the exact controller key spelling is anchored separately by
// TestActivationKeySpellingAnchor with verbatim JSON literals.
func activation(m map[string]activationEntry) func() ([]byte, bool) {
	data, err := json.Marshal(m)
	if err != nil {
		panic(err)
	}
	return func() ([]byte, bool) { return data, true }
}

// wrapperActivation is a convenience for the wrapper-only tests: a single-container object entry
// declaring just the activation-wrapper argv (shell left empty → normalizes to bash, skip-parity
// off) — so the migrated wrapper tests keep their byte-for-byte bash bodies.
func wrapperActivation(container string, argv ...string) func() ([]byte, bool) {
	return activation(map[string]activationEntry{container: {ActivationWrapper: argv}})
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

// TS-03-01: the assembled command body cd's to the mirrored cwd before the quoted command.
func TestBodyMirrorsCwd(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	body := bodyOf(t, rec.plan)
	// The cd target AND each command argv element are single-quoted (argv-exact, D183).
	if body != "cd '/work/proj' && 'idf.py' 'build'" {
		t.Errorf("body = %q, want %q", body, "cd '/work/proj' && 'idf.py' 'build'")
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
	if body != "cd '/home/coder' && 'ls'" {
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
		{"command form", []string{"esp-idf", "idf.py", "build"}, "cd '" + escSingle(evil) + "' && 'idf.py' 'build'"},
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

// TS-01-02 / WK-01 / D183: argv boundaries are PRESERVED — `cexec c idf.py build` and
// `cexec c 'idf.py build'` are now DIFFERENT commands (two argv words vs one), the exact opposite
// of the retired ssh-style flattening. The old equivalence was the root of the silent-collapse
// trap (tmp/cexec-ssh-semantics.md); its death is the feature.
func TestArgvBoundariesPreserved(t *testing.T) {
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

	b1, b2 := bodyOf(t, rec1.plan), bodyOf(t, rec2.plan)
	if !strings.HasSuffix(b1, "'idf.py' 'build'") {
		t.Errorf("multi-arg body = %q, want two quoted argv words", b1)
	}
	if !strings.HasSuffix(b2, "'idf.py build'") {
		t.Errorf("single-string body = %q, want ONE quoted argv word", b2)
	}
	if b1 == b2 {
		t.Errorf("multi-arg and single-string bodies are equal (%q) — argv boundaries collapsed", b1)
	}
}

// D183: the field-report incident shapes round-trip exactly — `sh -c 'exit 7'` ships as three
// quoted argv words (the remote shell re-parses them back to [sh -c "exit 7"]), and an argument
// carrying quotes, spaces, newlines, or an empty string survives via quoteArgv.
func TestQuoteArgvRoundTripShapes(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	if code := Run(d, []string{"esp-idf", "sh", "-c", "exit 7"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if body := bodyOf(t, rec.plan); body != "cd '/work/proj' && 'sh' '-c' 'exit 7'" {
		t.Errorf("body = %q, want the sh -c wrapper preserved as three argv words", body)
	}

	for _, c := range []struct {
		name string
		argv []string
		want string
	}{
		{"embedded single quote", []string{"echo", "it's"}, `'echo' 'it'\''s'`},
		{"empty-string element", []string{"printf", "%s", ""}, `'printf' '%s' ''`},
		{"newline in element", []string{"echo", "a\nb"}, "'echo' 'a\nb'"},
		{"metacharacters stay literal", []string{"echo", "$(id); `whoami` && rm"}, "'echo' '$(id); `whoami` && rm'"},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := quoteArgv(c.argv); got != c.want {
				t.Errorf("quoteArgv(%q) = %q, want %q", c.argv, got, c.want)
			}
		})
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

// --- TS-01: env denylist (FALSIFIABLE — the mirror keeps everything not denied) ---

// TS-01-01 / TS-01-02 / WK-01: the mirror is ambient − KUBECODER_* − the denylist. HOME, an arbitrary
// user var, and the surviving secret (GH_TOKEN) CROSS; every KUBECODER_* platform var (delivered
// natively by the controller — slice 088) and a representative of each denylist category are DROPPED.
func TestForwardEnvDenylist(t *testing.T) {
	src := map[string]string{
		// crossing: terminal/locale + HOME + arbitrary var + the surviving secret (accepted, R1/D-7)
		"TERM":      "xterm",
		"COLORTERM": "truecolor",
		"LANG":      "en_US.UTF-8",
		"LC_ALL":    "en_US.UTF-8",
		"HOME":      "/home/coder",
		"FOO":       "bar",
		"GH_TOKEN":  "ghp_x",
		// KUBECODER_* platform block — crossed the mirror before slice 088, now dropped (the controller
		// sets these natively, so a mirrored copy would only export-shadow the authoritative value).
		"KUBECODER_CONTROL_TOKEN": "secret",
		"KUBECODER_ENV_TOKEN":     "env-abc.s3cret",
		// denylist representatives — one per category:
		"PATH":                    "/bin",     // bookkeeping
		"PWD":                     "/x",       // bookkeeping
		"KUBERNETES_SERVICE_HOST": "10.0.0.1", // service-link (KUBERNETES_ prefix + _SERVICE_)
		"FOO_SERVICE_PORT":        "8080",     // service-link (_SERVICE_ and _PORT substrings)
		"LD_PRELOAD":              "/evil.so", // poisoner
		"PYTHONPATH":              "/x",       // poisoner
		// language homes — each denied so a dev-container root can't aim a different image's toolchain.
		"GOROOT":      "/usr/local/go",
		"GOPATH":      "/root/go",
		"JAVA_HOME":   "/usr/lib/jvm/x",
		"CARGO_HOME":  "/root/.cargo",
		"RUSTUP_HOME": "/root/.rustup",
		"MAVEN_HOME":  "/opt/maven",
	}
	got := forwardEnv(src)
	sort.Strings(got)

	// TS-01-01: the mirror keeps every ambient key that is not KUBECODER_*-prefixed and not denied.
	want := []string{
		"COLORTERM=truecolor",
		"FOO=bar",
		"GH_TOKEN=ghp_x",
		"HOME=/home/coder",
		"LANG=en_US.UTF-8",
		"LC_ALL=en_US.UTF-8",
		"TERM=xterm",
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("forwardEnv = %v, want EXACTLY %v", got, want)
	}

	keys := keySet(got)
	// HOME + arbitrary var + the surviving secret cross.
	for _, k := range []string{"HOME", "FOO", "GH_TOKEN"} {
		if !keys[k] {
			t.Errorf("%s did NOT cross — the mirror must keep every ambient key not KUBECODER_* and not denied", k)
		}
	}
	// WK-01: the KUBECODER_* platform block is dropped — the mirror carries none of it.
	if keys["KUBECODER_CONTROL_TOKEN"] || keys["KUBECODER_ENV_TOKEN"] {
		t.Error("a KUBECODER_* platform var crossed — the mirror must drop the whole KUBECODER_ prefix")
	}
	// TS-01-02: a representative of EACH denylist category is dropped (falsifiable per-category).
	if keys["PATH"] || keys["PWD"] {
		t.Error("a bookkeeping var crossed — PATH/PWD must be denied so the tool image's PATH wins")
	}
	if keys["KUBERNETES_SERVICE_HOST"] || keys["FOO_SERVICE_PORT"] {
		t.Error("a k8s service-link var crossed — the *_SERVICE_*/*_PORT/KUBERNETES_* family must be denied")
	}
	if keys["LD_PRELOAD"] || keys["PYTHONPATH"] {
		t.Error("a toolchain-poisoner var crossed — LD_*/PYTHON* must be denied")
	}
	// #117: the six language homes are denied — a mirrored dev-container root must not point a
	// different tool image's toolchain at a root that does not exist there.
	for _, k := range []string{"GOROOT", "GOPATH", "JAVA_HOME", "CARGO_HOME", "RUSTUP_HOME", "MAVEN_HOME"} {
		if keys[k] {
			t.Errorf("language-home var %s crossed — it must be denied (poisons a different image's toolchain)", k)
		}
	}
}

// WK-01/WK-02/WK-08: no KUBECODER_*-prefixed key survives the mirror — the plain platform vars, the
// two control-Secret tokens, AND the ambient-only KUBECODER_SESSION_NAME (the tenth var a reader
// expects to survive because it is not in the pod spec — it lives only in a session shell). A key
// spelled EXACTLY `KUBECODER_` is dropped; a key that merely CONTAINS the prefix still crosses (this
// is a PREFIX rule, not a substring rule).
func TestForwardEnvDropsKubecoderPrefix(t *testing.T) {
	got := forwardEnv(map[string]string{
		// the platform block — now delivered natively by the controller (slice 088)
		"KUBECODER_ENVIRONMENT_ID": "env-1",
		"KUBECODER_CONTROL_PORT":   "8080",
		"KUBECODER_CONTROLLER_URL": "http://c",
		"KUBECODER_WORK_ROOT":      "/work",
		"KUBECODER_TOOL_NAME":      "esp-idf",
		"KUBECODER_CONTROL_TOKEN":  "ctrl_secret",
		"KUBECODER_ENV_TOKEN":      "env-abc.s3cret",
		// the ambient-only tenth var — crossed the mirror before slice 088, dropped now
		"KUBECODER_SESSION_NAME": "claude-1",
		// exactly the prefix, nothing after — a valid POSIX name, still dropped
		"KUBECODER_": "x",
		// survivors: an ordinary var, a secret, and a var that merely CONTAINS the prefix mid-name
		"GH_TOKEN":          "ghp_x",
		"TERM":              "xterm",
		"MY_KUBECODER_HINT": "keep",
	})
	want := []string{"GH_TOKEN=ghp_x", "MY_KUBECODER_HINT=keep", "TERM=xterm"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("forwardEnv = %v, want EXACTLY %v (every KUBECODER_ prefix dropped; a mid-name substring kept)", got, want)
	}
	// Falsifiable: no surviving key is KUBECODER_*-prefixed (a mid-name substring like
	// MY_KUBECODER_HINT is fine — the rule is a prefix, not a substring).
	for _, kv := range got {
		if strings.HasPrefix(kv, "KUBECODER_") {
			t.Errorf("forwardEnv kept a KUBECODER_*-prefixed key: %q", kv)
		}
	}
}

// TS-01-03: LC_* and a secret both cross without TERM present; output sorted.
func TestForwardEnvLCPrefixAndSecretCross(t *testing.T) {
	got := forwardEnv(map[string]string{
		"LC_TIME":     "C",
		"LC_MESSAGES": "C",
		"GH_TOKEN":    "ghp_x",
	})
	sort.Strings(got)
	want := []string{"GH_TOKEN=ghp_x", "LC_MESSAGES=C", "LC_TIME=C"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("forwardEnv = %v, want %v (LC_* + secret cross, no TERM)", got, want)
	}
}

// TS-01-05: envDenied matches the k8s service-link family + the exact bookkeeping/poisoner names,
// and never HOME/GH_TOKEN/an arbitrary var.
func TestEnvDenied(t *testing.T) {
	for _, k := range []string{
		"PATH", "PWD", "OLDPWD", "SHLVL", "_", "HOSTNAME", // bookkeeping
		"LD_PRELOAD", "PYTHONPATH", "NODE_OPTIONS", "SSL_CERT_FILE", // poisoners
		"GOROOT", "GOPATH", "JAVA_HOME", "CARGO_HOME", "RUSTUP_HOME", "MAVEN_HOME", // language homes (#117)
		"KUBERNETES_SERVICE_HOST", "KUBERNETES_PORT_443_TCP", // KUBERNETES_ prefix
		"FOO_SERVICE_HOST", "APP_SERVICE_PORT", "REDIS_PORT_6379_TCP", // _SERVICE_/_PORT substrings
	} {
		if !envDenied(k) {
			t.Errorf("envDenied(%q) = false, want true", k)
		}
	}
	for _, k := range []string{"HOME", "GH_TOKEN", "FOO", "TERM", "LANG", "LC_ALL", "SUPPORT", "TRANSPORT", "MY_JAVA_HOME", "GOROOT_HINT"} {
		if envDenied(k) {
			t.Errorf("envDenied(%q) = true, want false (must cross)", k)
		}
	}
}

// #117: the language-home denials are EXACT-name. HOME still crosses (it is not a language home), and
// a user var that merely CONTAINS a language-home name (MY_JAVA_HOME) or has one as a prefix
// (GOROOT_HINT) still crosses — over-matching the exact list to a substring rule would be a regression.
func TestForwardEnvLanguageHomesAreExactName(t *testing.T) {
	got := forwardEnv(map[string]string{
		"HOME":         "/home/coder",  // not a language home — always crosses
		"JAVA_HOME":    "/usr/lib/jvm", // exact language home — denied
		"MY_JAVA_HOME": "/opt/custom",  // user var containing the name — crosses (exact-name denylist)
		"GOROOT_HINT":  "/x",           // GOROOT as a prefix — crosses
	})
	sort.Strings(got)
	want := []string{"GOROOT_HINT=/x", "HOME=/home/coder", "MY_JAVA_HOME=/opt/custom"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("forwardEnv = %v, want EXACTLY %v (HOME + non-exact matches cross; JAVA_HOME denied)", got, want)
	}
}

// TS-02-01: the resolved plan mirrors HOME + secrets + terminal vars; a denied bookkeeping var stays off.
func TestPlanEnvMirrored(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Env = map[string]string{"TERM": "xterm", "HOME": "/home/coder", "GH_TOKEN": "ghp_x", "PATH": "/bin"}
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	keys := keySet(rec.plan.EnvVars)
	for _, k := range []string{"TERM", "HOME", "GH_TOKEN"} {
		if !keys[k] {
			t.Errorf("plan.EnvVars missing %s: %v", k, rec.plan.EnvVars)
		}
	}
	if keys["PATH"] {
		t.Errorf("plan.EnvVars leaked a denied bookkeeping var (PATH): %v", rec.plan.EnvVars)
	}
}

// TS-02-02 / WK-01: the mirrored env is exported INTO the bash -lc body (the exec subresource cannot
// set env vars) — HOME + terminal/locale + the surviving secret (GH_TOKEN) are exported, while a
// denied bookkeeping var (PATH) AND every KUBECODER_* platform var (delivered natively — slice 088,
// including the ambient-only KUBECODER_SESSION_NAME) are NOT.
func TestBodyExportsMirroredEnv(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	d.Env = map[string]string{
		"TERM":                    "xterm",
		"LANG":                    "en_US.UTF-8",
		"HOME":                    "/home/coder",
		"GH_TOKEN":                "ghp_secret",
		"KUBECODER_CONTROL_TOKEN": "ctrl_secret",
		"KUBECODER_SESSION_NAME":  "claude-1",
		"PATH":                    "/bin",
	}
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	body := bodyOf(t, rec.plan)
	if !strings.HasPrefix(body, "export ") {
		t.Errorf("body = %q, want a leading export clause", body)
	}
	// HOME + terminal/locale + the surviving secret are all exported (single-quoted).
	for _, want := range []string{"TERM='xterm'", "LANG='en_US.UTF-8'", "HOME='/home/coder'", "GH_TOKEN='ghp_secret'"} {
		if !strings.Contains(body, want) {
			t.Errorf("body = %q, want it to export %q", body, want)
		}
	}
	if !strings.Contains(body, "cd '/work/proj' && 'idf.py' 'build'") {
		t.Errorf("body = %q, want the cwd + quoted command after the exports", body)
	}
	// a denied bookkeeping var is NOT exported (so the tool image's own PATH wins).
	if strings.Contains(body, "PATH=") {
		t.Errorf("body = %q exported the denied PATH", body)
	}
	// no KUBECODER_* platform var is exported — the controller sets it natively, so a mirrored copy
	// would only export-shadow the authoritative value (slice 088).
	if strings.Contains(body, "KUBECODER_") {
		t.Errorf("body = %q exported a KUBECODER_* platform var (must not cross the mirror)", body)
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

// A malicious env KEY (a non-POSIX name carrying shell metacharacters) is DROPPED by the POSIX-name
// guard, so it can never be written raw into an `export KEY=…` statement and inject a command. POSIX
// name validation runs BEFORE both the KUBECODER_ prefix exclusion and the denylist, and is the
// injection guard (security/R5/D031, WK-03) — including for a malformed KUBECODER_-prefixed key,
// which the guard drops FIRST so the prefix check is never the thing keeping shell out of the clause.
func TestForwardEnvDropsMalformedKey(t *testing.T) {
	got := forwardEnv(map[string]string{
		"LC_ALL":                  "C", // legitimate — kept
		"LC_x; echo PWNED":        "v", // injects via the KEY — must be dropped
		"KUBECODER_x; echo PWNED": "v", // malformed AND KUBECODER_-prefixed — the POSIX guard drops it FIRST
		"LC_a=b":                  "v", // embedded '=' — malformed name, dropped
		"LC_ ":                    "v", // space — malformed name, dropped
		"LC_$(id)":                "v", // command substitution in the name, dropped
		"TERM\nLC_y=pwn":          "v", // newline-injected key, dropped
		"2LC_BAD":                 "v", // leading digit — not a POSIX name, dropped
	})
	want := []string{"LC_ALL=C"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("forwardEnv = %v, want EXACTLY %v (every malformed key dropped)", got, want)
	}
	// Falsifiable: assembling the export prefix from the kept set yields a body with no injected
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
	// Only the kept, POSIX-valid keys are exported.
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
	want := []string{"bash", "-lc", "cd '/work/proj' && 'ls'"}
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

// --- TS-02: activation-map read + parse (Activation seam, parseActivation, resolveActivation) ---

func TestParseActivation(t *testing.T) {
	// present object value carrying all three fields
	m, err := parseActivation([]byte(`{"esp-idf":{"shell":"bash","skipParityChecks":false,"activationWrapper":["/opt/esp/entrypoint.sh","--x"]}}`))
	if err != nil {
		t.Fatalf("parseActivation(present) err = %v", err)
	}
	got := m["esp-idf"]
	if got.Shell != "bash" || got.SkipParityChecks || !reflect.DeepEqual(got.ActivationWrapper, []string{"/opt/esp/entrypoint.sh", "--x"}) {
		t.Errorf("parseActivation = %+v, want the esp-idf object", got)
	}
	// empty object → empty map, no error
	if m, err := parseActivation([]byte(`{}`)); err != nil || len(m) != 0 {
		t.Errorf("parseActivation({}) = (%v, %v), want (empty, nil)", m, err)
	}
	// malformed JSON → error
	if _, err := parseActivation([]byte(`{bad`)); err == nil {
		t.Error("parseActivation(malformed) err = nil, want a parse error")
	}
	// empty / 0-byte input → error (Minor-5: the controller always writes at least `{}`).
	if _, err := parseActivation([]byte(``)); err == nil {
		t.Error("parseActivation(empty) err = nil, want a parse error (0-byte file is a controller bug)")
	}
	// TS-02-07: an OLD array-form per-tool value now fails to parse (clean break, no dual-format).
	if _, err := parseActivation([]byte(`{"esp-idf":["/opt/esp/entrypoint.sh"]}`)); err == nil {
		t.Error("parseActivation(old array form) err = nil, want a type error (clean break)")
	}
}

// TS-02: resolveActivation reads the widened per-tool object value and normalizes it to a defaulted
// toolActivation (shell/skip/wrapper), with all-defaults on an absent key/file and a malformed/array
// value surfaced as an error.
func TestResolveActivation(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)

	// TS-02-01: present object with shell/skip/wrapper → resolved verbatim.
	d.Activation = activation(map[string]activationEntry{
		"kaniko": {Shell: "sh", SkipParityChecks: true, ActivationWrapper: []string{"/w"}},
	})
	if act, err := resolveActivation(d, "kaniko"); err != nil ||
		act.Shell != "sh" || !act.SkipParityChecks || !reflect.DeepEqual(act.Wrapper, []string{"/w"}) {
		t.Errorf("resolveActivation(present) = (%+v, %v), want {sh true [/w]}", act, err)
	}

	// TS-02-02: present object with an empty/zero-value shell → shell normalizes to bash (skip/nil kept).
	d.Activation = activation(map[string]activationEntry{"kaniko": {SkipParityChecks: true}})
	if act, err := resolveActivation(d, "kaniko"); err != nil ||
		act.Shell != "bash" || !act.SkipParityChecks || act.Wrapper != nil {
		t.Errorf("resolveActivation(empty shell) = (%+v, %v), want {bash true nil}", act, err)
	}

	// TS-02-03: present map without the target container key → all-defaults, no error.
	if act, err := resolveActivation(d, "other"); err != nil ||
		act.Shell != "bash" || act.SkipParityChecks || act.Wrapper != nil {
		t.Errorf("resolveActivation(missing key) = (%+v, %v), want all-defaults", act, err)
	}

	// TS-02-04: absent/unreadable file (ok=false) → all-defaults, no error, proceed (A4).
	d.Activation = absentActivation
	if act, err := resolveActivation(d, "kaniko"); err != nil ||
		act.Shell != "bash" || act.SkipParityChecks || act.Wrapper != nil {
		t.Errorf("resolveActivation(absent) = (%+v, %v), want all-defaults", act, err)
	}

	// malformed present file → error.
	d.Activation = func() ([]byte, bool) { return []byte(`{bad`), true }
	if _, err := resolveActivation(d, "kaniko"); err == nil {
		t.Error("resolveActivation(malformed) err = nil, want a parse error")
	}

	// TS-02-07: an old array-form value → error (clean break, no dual-format tolerance).
	d.Activation = func() ([]byte, bool) { return []byte(`{"esp-idf":["/w"]}`), true }
	if _, err := resolveActivation(d, "esp-idf"); err == nil {
		t.Error("resolveActivation(old array form) err = nil, want a type error (clean break)")
	}
}

// TS-03-04: a malformed activation file is a setup error (255) surfaced BEFORE any exec.
func TestRunMalformedActivationIsSetupError(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Activation = func() ([]byte, bool) { return []byte(`{bad`), true }
	if code := Run(d, []string{"esp-idf", "ls"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d", code, exitSetup)
	}
	if rec.called {
		t.Error("exec seam was called despite a malformed activation file")
	}
	if !strings.Contains(errb.String(), "tool-activation") {
		t.Errorf("stderr = %q, want a malformed-activation message", errb.String())
	}
}

// Minor-5: a present-but-empty (0-byte) activation file is the loud-255 case, not the A4 proceed path.
func TestRunEmptyActivationFileIsSetupError(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Activation = func() ([]byte, bool) { return []byte(``), true }
	if code := Run(d, []string{"esp-idf", "ls"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d for an empty activation file", code, exitSetup)
	}
	if rec.called {
		t.Error("exec seam was called despite an empty (malformed) activation file")
	}
	if !strings.Contains(errb.String(), "tool-activation") {
		t.Errorf("stderr = %q, want a malformed-activation message", errb.String())
	}
}

// TS-02-07: an OLD array-form per-tool value is a setup error (255) via Run — the clean break has no
// dual-format tolerance, so a stale controller value fails loud rather than silently mis-parsing.
func TestRunOldArrayFormActivationIsSetupError(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Activation = func() ([]byte, bool) { return []byte(`{"esp-idf":["/opt/esp/entrypoint.sh"]}`), true }
	if code := Run(d, []string{"esp-idf", "ls"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d for an old array-form activation value", code, exitSetup)
	}
	if rec.called {
		t.Error("exec seam was called despite an old array-form activation value")
	}
	if !strings.Contains(errb.String(), "tool-activation") {
		t.Errorf("stderr = %q, want a malformed-activation message", errb.String())
	}
}

// --- TS-04: activation-wrapper prepend (assembleBody / wrapperPrefix) ---

// TS-04-01: the wrapper is prepended AFTER the exports and the cd, before the command.
func TestBodyWrapperCommandForm(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	d.Env = map[string]string{"TERM": "xterm"}
	d.Activation = wrapperActivation("esp-idf", "/opt/esp/entrypoint.sh")
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	body := bodyOf(t, rec.plan)
	want := "export TERM='xterm'; cd '/work/proj' && '/opt/esp/entrypoint.sh' 'idf.py' 'build'"
	if body != want {
		t.Errorf("body = %q\nwant %q", body, want)
	}
}

// TS-04-02: each wrapper argv element is shellSingleQuote'd THEN space-joined THEN prepended (A5),
// so an element with a space and a single quote keeps its argv boundary.
func TestBodyWrapperPerElementQuoting(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	d.Activation = wrapperActivation("esp-idf", "my wrapper", "--flag", "a'b")
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	body := bodyOf(t, rec.plan)
	want := "cd '/work/proj' && 'my wrapper' '--flag' 'a'\\''b' 'idf.py' 'build'"
	if body != want {
		t.Errorf("body = %q\nwant %q", body, want)
	}
}

// TS-04-03: the -s form wraps the script through the wrapper via `bash -s` fed a quoted heredoc;
// stdin stays unattached and the script is passed verbatim.
func TestBodyWrapperScriptForm(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	d.Stdin = strings.NewReader("echo hi\nidf.py build\n")
	d.Activation = wrapperActivation("esp-idf", "/opt/esp/entrypoint.sh")
	if code := Run(d, []string{"esp-idf", "-s"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	body := bodyOf(t, rec.plan)
	want := "cd '/work/proj' && '/opt/esp/entrypoint.sh' bash -s <<'" + heredocSentinel + "'\necho hi\nidf.py build\n\n" + heredocSentinel
	if body != want {
		t.Errorf("body = %q\nwant %q", body, want)
	}
	if rec.plan.Stdin {
		t.Error("plan.Stdin = true, want false for the -s wrapper form (stdin already read)")
	}
	if rec.stdin != nil {
		t.Errorf("seam stdin = %v, want nil for the -s wrapper form", rec.stdin)
	}
}

// TS-04-04: with NO wrapper declared the body is byte-identical to today (both forms).
func TestBodyNoWrapperUnchanged(t *testing.T) {
	// command form
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("command Run = %d, want 0", code)
	}
	if body := bodyOf(t, rec.plan); body != "cd '/work/proj' && 'idf.py' 'build'" {
		t.Errorf("command body = %q, want the no-wrapper body (no wrapper clause prepended)", body)
	}

	// -s script form
	rec2 := &recordedExec{}
	d2, _, _ := baseDeps(rec2)
	d2.Pwd = "/work/proj"
	d2.Stdin = strings.NewReader("echo hi\n")
	if code := Run(d2, []string{"esp-idf", "-s"}); code != 0 {
		t.Fatalf("-s Run = %d, want 0", code)
	}
	if body := bodyOf(t, rec2.plan); body != "cd '/work/proj'\necho hi\n" {
		t.Errorf("-s body = %q, want the unchanged no-wrapper -s body", body)
	}
}

// --- TS-05: preflight pure layer (probeBody / parseProbe / interpretPreflight) ---

// TS-05-01: probeBody starts with the export prefix, checks passwd + HOME, and only includes the
// `command -v` wrapper check when a wrapper argv0 is given (quoted).
func TestProbeBody(t *testing.T) {
	withWrapper := probeBody("export TERM='xterm'; ", "/opt/esp/entrypoint.sh")
	if !strings.HasPrefix(withWrapper, "export TERM='xterm'; ") {
		t.Errorf("probeBody = %q, want it to start with the export prefix", withWrapper)
	}
	for _, want := range []string{"getent passwd", "CEXEC_PF passwd", "CEXEC_PF home", "command -v -- '/opt/esp/entrypoint.sh'", "CEXEC_PF wrapper"} {
		if !strings.Contains(withWrapper, want) {
			t.Errorf("probeBody = %q, want it to contain %q", withWrapper, want)
		}
	}
	noWrapper := probeBody("", "")
	if strings.Contains(noWrapper, "command -v") || strings.Contains(noWrapper, "CEXEC_PF wrapper") {
		t.Errorf("probeBody(no wrapper) = %q, want the wrapper check omitted", noWrapper)
	}
	if !strings.Contains(noWrapper, "CEXEC_PF passwd") || !strings.Contains(noWrapper, "CEXEC_PF home") {
		t.Errorf("probeBody(no wrapper) = %q, want the passwd + home checks", noWrapper)
	}
}

// TS-05-02: parseProbe reads only CEXEC_PF sentinel lines; absent lines leave Checked=false.
func TestParseProbe(t *testing.T) {
	res := parseProbe("noise line\nCEXEC_PF passwd ok\nCEXEC_PF home bad\ngarbage CEXEC_PF nope\nCEXEC_PF wrapper missing\n")
	if !res.passwdChecked || !res.passwdOK {
		t.Errorf("passwd = (checked %v, ok %v), want (true, true)", res.passwdChecked, res.passwdOK)
	}
	if !res.homeChecked || res.homeOK {
		t.Errorf("home = (checked %v, ok %v), want (true, false)", res.homeChecked, res.homeOK)
	}
	if !res.wrapperChecked || res.wrapperOK {
		t.Errorf("wrapper = (checked %v, ok %v), want (true, false)", res.wrapperChecked, res.wrapperOK)
	}

	// absent lines → Checked=false (no verdict).
	res2 := parseProbe("CEXEC_PF passwd ok\n")
	if res2.homeChecked || res2.wrapperChecked {
		t.Errorf("res2 = %+v, want home/wrapper unchecked when their lines are absent", res2)
	}
}

// TS-05-03..07 + TS-03-01..03: interpretPreflight warn/hard-error policy, including the skip-parity gate.
func TestInterpretPreflight(t *testing.T) {
	wrapper := []string{"/opt/esp/entrypoint.sh"}

	// TS-05-03: no passwd → warn, no hard error.
	if w, h := interpretPreflight(preflightResult{passwdChecked: true, passwdOK: false}, nil, "esp-idf", false); len(w) != 1 || h != "" {
		t.Errorf("passwd-missing = (%v, %q), want one warning + no hard error", w, h)
	} else if !strings.Contains(w[0], "I have no name!") || !strings.Contains(w[0], "esp-idf") {
		t.Errorf("passwd warning = %q, want the 'I have no name!' + container guidance", w[0])
	}

	// TS-05-04: HOME bad → warn, no hard error.
	if w, h := interpretPreflight(preflightResult{homeChecked: true, homeOK: false}, nil, "esp-idf", false); len(w) != 1 || h != "" {
		t.Errorf("home-bad = (%v, %q), want one warning + no hard error", w, h)
	} else if !strings.Contains(w[0], "HOME") {
		t.Errorf("home warning = %q, want a HOME message", w[0])
	}

	// TS-05-05: wrapper missing AND declared → hard error naming wrapper + tool, no warnings.
	if w, h := interpretPreflight(preflightResult{wrapperChecked: true, wrapperOK: false}, wrapper, "esp-idf", false); len(w) != 0 || h == "" {
		t.Errorf("wrapper-missing declared = (%v, %q), want no warnings + a hard error", w, h)
	} else if !strings.Contains(h, "/opt/esp/entrypoint.sh") || !strings.Contains(h, "esp-idf") {
		t.Errorf("hard error = %q, want it to name the wrapper + the tool", h)
	}

	// TS-05-06: wrapper missing but NONE declared → no hard error.
	if _, h := interpretPreflight(preflightResult{wrapperChecked: true, wrapperOK: false}, nil, "esp-idf", false); h != "" {
		t.Errorf("wrapper-missing undeclared hard error = %q, want none", h)
	}

	// TS-05-07: all ok → nothing.
	if w, h := interpretPreflight(preflightResult{passwdChecked: true, passwdOK: true, homeChecked: true, homeOK: true, wrapperChecked: true, wrapperOK: true}, wrapper, "esp-idf", false); len(w) != 0 || h != "" {
		t.Errorf("all-ok = (%v, %q), want nothing", w, h)
	}

	// TS-03-01: skip-parity with passwd missing AND home bad → BOTH warnings muted, no hard error.
	if w, h := interpretPreflight(preflightResult{passwdChecked: true, passwdOK: false, homeChecked: true, homeOK: false}, nil, "kaniko", true); len(w) != 0 || h != "" {
		t.Errorf("skip-parity passwd+home bad = (%v, %q), want no warnings + no hard error", w, h)
	}

	// TS-03-02: WITHOUT skip-parity the same probe emits BOTH warnings (the muting is what changes).
	if w, h := interpretPreflight(preflightResult{passwdChecked: true, passwdOK: false, homeChecked: true, homeOK: false}, nil, "kaniko", false); len(w) != 2 || h != "" {
		t.Errorf("no-skip passwd+home bad = (%v, %q), want two warnings + no hard error", w, h)
	}

	// TS-03-03: skip-parity does NOT mute the declared-wrapper hard error (still fires, still names it).
	if w, h := interpretPreflight(preflightResult{passwdChecked: true, passwdOK: false, homeChecked: true, homeOK: false, wrapperChecked: true, wrapperOK: false}, wrapper, "kaniko", true); len(w) != 0 || h == "" {
		t.Errorf("skip-parity wrapper-missing = (%v, %q), want no warnings + the hard error still fires", w, h)
	} else if !strings.Contains(h, "/opt/esp/entrypoint.sh") || !strings.Contains(h, "kaniko") {
		t.Errorf("hard error = %q, want it to name the wrapper + the tool even under skip-parity", h)
	}
}

// --- TS-06: preflight via Run (Probe seam integration) ---

// TS-06-01: a no-passwd probe warns on stderr but the command still runs (exit unchanged).
func TestPreflightNoPasswdWarns(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Probe = func(context.Context, ProbeRequest) (string, error) {
		return "CEXEC_PF passwd missing\nCEXEC_PF home ok\n", nil
	}
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0 (warn is non-fatal)", code)
	}
	if !rec.called {
		t.Error("exec seam was NOT called after a non-fatal preflight warning")
	}
	if !strings.Contains(errb.String(), "I have no name!") {
		t.Errorf("stderr = %q, want the no-passwd warning", errb.String())
	}
}

// TS-06-02: a HOME-not-writable probe warns but the command still runs.
func TestPreflightHomeWarns(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Probe = func(context.Context, ProbeRequest) (string, error) {
		return "CEXEC_PF passwd ok\nCEXEC_PF home bad\n", nil
	}
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if !rec.called {
		t.Error("exec seam was NOT called after a non-fatal HOME warning")
	}
	if !strings.Contains(errb.String(), "HOME") {
		t.Errorf("stderr = %q, want the HOME warning", errb.String())
	}
}

// TS-06-03: a declared wrapper the probe can't resolve is a hard error — exit 255, no real exec,
// stderr names the wrapper + the tool.
func TestPreflightWrapperHardError(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Activation = wrapperActivation("esp-idf", "/opt/esp/entrypoint.sh")
	d.Probe = func(context.Context, ProbeRequest) (string, error) {
		return "CEXEC_PF passwd ok\nCEXEC_PF home ok\nCEXEC_PF wrapper missing\n", nil
	}
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d (declared-wrapper hard error)", code, exitSetup)
	}
	if rec.called {
		t.Error("exec seam was called despite a declared-wrapper hard error")
	}
	if !strings.Contains(errb.String(), "/opt/esp/entrypoint.sh") || !strings.Contains(errb.String(), "esp-idf") {
		t.Errorf("stderr = %q, want it to name the wrapper + the tool", errb.String())
	}
}

// TS-06-04: a healthy probe produces no preflight warnings and the command runs.
func TestPreflightHealthyIsSilent(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if !rec.called {
		t.Error("exec seam was NOT called on the healthy path")
	}
	if errb.Len() != 0 {
		t.Errorf("stderr = %q, want no preflight diagnostics on the healthy path", errb.String())
	}
}

// TS-06-05: a "wrapper missing" verdict with NO declared wrapper is not a hard error.
func TestPreflightWrapperMissingButNoneDeclared(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	// no Activation → no wrapper declared
	d.Probe = func(context.Context, ProbeRequest) (string, error) {
		return "CEXEC_PF passwd ok\nCEXEC_PF home ok\nCEXEC_PF wrapper missing\n", nil
	}
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0 (no wrapper declared → not a hard error)", code)
	}
	if !rec.called {
		t.Error("exec seam was NOT called when no wrapper was declared")
	}
}

// TS-06-06: a probe transport failure is advisory — warn + proceed to the real exec.
func TestPreflightProbeErrorIsAdvisory(t *testing.T) {
	// no wrapper declared → generic advisory message
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Probe = func(context.Context, ProbeRequest) (string, error) {
		return "", fmt.Errorf("dial tcp: connection refused")
	}
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0 (probe failure is advisory)", code)
	}
	if !rec.called {
		t.Error("exec seam was NOT called after an advisory probe failure")
	}
	if !strings.Contains(errb.String(), "preflight probe could not run") {
		t.Errorf("stderr = %q, want the advisory probe-failure warning", errb.String())
	}

	// Minor-4: a declared wrapper + probe failure → the warning states the wrapper was NOT verified.
	rec2 := &recordedExec{}
	d2, _, errb2 := baseDeps(rec2)
	d2.Activation = wrapperActivation("esp-idf", "/opt/esp/entrypoint.sh")
	d2.Probe = func(context.Context, ProbeRequest) (string, error) {
		return "", fmt.Errorf("dial tcp: connection refused")
	}
	if code := Run(d2, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0 (probe failure is advisory even with a declared wrapper)", code)
	}
	if !rec2.called {
		t.Error("exec seam was NOT called after an advisory probe failure with a declared wrapper")
	}
	if !strings.Contains(errb2.String(), "NOT verified") || !strings.Contains(errb2.String(), "/opt/esp/entrypoint.sh") {
		t.Errorf("stderr = %q, want the wrapper-NOT-verified advisory", errb2.String())
	}
}

// TS-06-07: the probe runs `bash -lc <body>` at the discovered target, and its export prefix carries
// HOME ALONE — NOT the real command's full mirror. The absence of a representative non-HOME var
// (TERM) and of a secret-shaped one (GH_TOKEN) from the probe body is the security value of the
// narrowing; the `command -v` check for the declared argv0 is still present.
func TestPreflightProbeRequestShape(t *testing.T) {
	rp := &recordedProbe{out: "CEXEC_PF passwd ok\nCEXEC_PF home ok\nCEXEC_PF wrapper ok\n"}
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Probe = rp.run
	d.Env = map[string]string{"HOME": "/home/coder", "TERM": "xterm", "GH_TOKEN": "ghp_secret"}
	d.Activation = wrapperActivation("esp-idf", "/opt/esp/entrypoint.sh")
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if !rp.called {
		t.Fatal("probe seam was not called")
	}
	if rp.req.Namespace != "kubecoder-prd" || rp.req.Pod != "kc-pod" || rp.req.Container != "esp-idf" {
		t.Errorf("probe target = (ns %q, pod %q, container %q), want the discovered target", rp.req.Namespace, rp.req.Pod, rp.req.Container)
	}
	if len(rp.req.Command) != 3 || rp.req.Command[0] != "bash" || rp.req.Command[1] != "-lc" {
		t.Fatalf("probe Command = %v, want [bash -lc <body>]", rp.req.Command)
	}
	probe := rp.req.Command[2]
	// The probe exports HOME and ONLY HOME.
	if !strings.HasPrefix(probe, "export HOME='/home/coder'; ") {
		t.Errorf("probe body = %q, want it to start with a HOME-only export prefix", probe)
	}
	// The real command still mirrors the full set — so this proves the probe was NARROWED relative to
	// the real run, not that the mirror itself shrank.
	realPrefix := exportPrefix(rec.plan.EnvVars)
	if !strings.Contains(realPrefix, "TERM='xterm'") || !strings.Contains(realPrefix, "GH_TOKEN='ghp_secret'") {
		t.Fatalf("real export prefix = %q, want it to still carry TERM + the secret (mirror unchanged)", realPrefix)
	}
	// The security value of the change: NEITHER a representative non-HOME var NOR a secret-shaped one
	// appears anywhere in the diagnostic probe body.
	if strings.Contains(probe, "TERM=") {
		t.Errorf("probe body = %q leaked a non-HOME mirrored var (TERM) — the probe must carry HOME only", probe)
	}
	if strings.Contains(probe, "GH_TOKEN") || strings.Contains(probe, "ghp_secret") {
		t.Errorf("probe body = %q leaked a secret-bearing mirrored var (GH_TOKEN) — the security value of the narrowing", probe)
	}
	// … and the command -v check for the declared argv0 is still present.
	if !strings.Contains(probe, "command -v -- '/opt/esp/entrypoint.sh'") {
		t.Errorf("probe body = %q, want the command -v check for the declared wrapper", probe)
	}
}

// TestPreflightHardErrorStopsBeforeExec guards the two invariants that ARE observable on the
// preflight hard-error (stop) path: (1) A2 — the real exec is NEVER called (a broken declared
// wrapper prevents the command), Run returns exitSetup; and (2) no probe-goroutine leak — the ctx
// the probe seam received is torn down (Done) after Run returns. On this path d.Exec is never
// called, so nothing consumes Run's parent ctx; the probe ctx is a WithTimeout child that preflight
// cancels on return, so "Run's parent defer fired" is not independently observable through any seam
// here (removing it would not change observable state) — this test therefore does not claim to
// guard that ordering, only the stop-before-exec + probe-ctx-teardown invariants.
func TestPreflightHardErrorStopsBeforeExec(t *testing.T) {
	rp := &recordedProbe{out: "CEXEC_PF passwd ok\nCEXEC_PF home ok\nCEXEC_PF wrapper missing\n"}
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Probe = rp.run
	d.Activation = wrapperActivation("esp-idf", "/opt/esp/entrypoint.sh")
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d", code, exitSetup)
	}
	if rec.called {
		t.Error("real exec was called on the hard-error path (A2: a broken declared wrapper must prevent the command)")
	}
	if rp.ctxAtCall == nil {
		t.Fatal("probe seam was not called")
	}
	select {
	case <-rp.ctxAtCall.Done():
		// good: the probe ctx is torn down after Run returned — no probe-goroutine leak.
	default:
		t.Error("probe ctx was NOT cancelled after a preflight hard-error return (probe-ctx leak)")
	}
}

// Minor-3: the probe is bounded by preflightTimeout; a wedged probe that only returns on ctx.Done()
// hits the timeout and takes the advisory path (warn + proceed) without a real wall-clock wait.
func TestPreflightTimeoutIsAdvisory(t *testing.T) {
	prev := preflightTimeout
	preflightTimeout = 5 * time.Millisecond
	defer func() { preflightTimeout = prev }()

	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Probe = func(ctx context.Context, _ ProbeRequest) (string, error) {
		<-ctx.Done()
		return "", ctx.Err()
	}
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0 (timeout → advisory)", code)
	}
	if !rec.called {
		t.Error("exec seam was NOT called after an advisory probe timeout")
	}
	if !strings.Contains(errb.String(), "preflight probe could not run") {
		t.Errorf("stderr = %q, want the advisory timeout warning", errb.String())
	}
}

// --- TS-01: per-tool shell threading at all three sites ---

// TS-01-01: with an empty shell field the command form stays `bash -lc` byte-for-byte (an explicit
// entry is present for the container, so this also proves a present entry defaults the shell to bash).
func TestShellThreadingDefaultBash(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	d.Activation = activation(map[string]activationEntry{"esp-idf": {}})
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	want := []string{"bash", "-lc", "cd '/work/proj' && 'idf.py' 'build'"}
	if !reflect.DeepEqual(rec.plan.Command, want) {
		t.Errorf("plan.Command = %v, want %v", rec.plan.Command, want)
	}
}

// TS-01-02: a tool declaring shell "sh" runs the command form under `sh -lc`; the body (exports/cd/
// command) is otherwise byte-for-byte unchanged (the shell token is literal, only Command[0] differs).
func TestShellThreadingCommandFormSh(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	d.Activation = activation(map[string]activationEntry{"kaniko": {Shell: "sh"}})
	if code := Run(d, []string{"kaniko", "build.sh", "--context=/work/x"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	want := []string{"sh", "-lc", "cd '/work/proj' && 'build.sh' '--context=/work/x'"}
	if !reflect.DeepEqual(rec.plan.Command, want) {
		t.Errorf("plan.Command = %v, want %v", rec.plan.Command, want)
	}
}

// TS-01-03 / TS-01-04: the inner -s+wrapper shell token is the resolved shell, written literally and
// unquoted (non-login). `sh` when declared; `bash` (byte-for-byte with today) by default.
func TestShellThreadingInnerScriptShell(t *testing.T) {
	for _, c := range []struct {
		name  string
		entry activationEntry
		shell string
	}{
		{"sh declared", activationEntry{Shell: "sh", ActivationWrapper: []string{"/opt/esp/entrypoint.sh"}}, "sh"},
		{"bash default", activationEntry{ActivationWrapper: []string{"/opt/esp/entrypoint.sh"}}, "bash"},
	} {
		t.Run(c.name, func(t *testing.T) {
			rec := &recordedExec{}
			d, _, _ := baseDeps(rec)
			d.Pwd = "/work/proj"
			d.Stdin = strings.NewReader("echo hi\nidf.py build\n")
			d.Activation = activation(map[string]activationEntry{"esp-idf": c.entry})
			if code := Run(d, []string{"esp-idf", "-s"}); code != 0 {
				t.Fatalf("Run = %d, want 0", code)
			}
			body := bodyOfShell(t, rec.plan, c.shell)
			want := "cd '/work/proj' && '/opt/esp/entrypoint.sh' " + c.shell + " -s <<'" + heredocSentinel + "'\necho hi\nidf.py build\n\n" + heredocSentinel
			if body != want {
				t.Errorf("body = %q\nwant %q", body, want)
			}
		})
	}
}

// TS-01-05 / TS-01-06: the preflight probe runs under the resolved shell too — `sh` when declared,
// `bash` by default; the probe body content is unchanged.
func TestShellThreadingProbeCommand(t *testing.T) {
	for _, c := range []struct {
		name  string
		entry activationEntry
		shell string
	}{
		{"sh declared", activationEntry{Shell: "sh"}, "sh"},
		{"bash default", activationEntry{}, "bash"},
	} {
		t.Run(c.name, func(t *testing.T) {
			rp := &recordedProbe{out: "CEXEC_PF passwd ok\nCEXEC_PF home ok\n"}
			rec := &recordedExec{}
			d, _, _ := baseDeps(rec)
			d.Probe = rp.run
			d.Activation = activation(map[string]activationEntry{"kaniko": c.entry})
			if code := Run(d, []string{"kaniko", "build.sh"}); code != 0 {
				t.Fatalf("Run = %d, want 0", code)
			}
			if !rp.called {
				t.Fatal("probe seam was not called")
			}
			if len(rp.req.Command) != 3 || rp.req.Command[0] != c.shell || rp.req.Command[1] != "-lc" {
				t.Errorf("probe Command = %v, want [%s -lc <body>]", rp.req.Command, c.shell)
			}
			// probe body is unchanged (the passwd + home sentinels are still emitted).
			body := rp.req.Command[2]
			if !strings.Contains(body, "CEXEC_PF passwd") || !strings.Contains(body, "CEXEC_PF home") {
				t.Errorf("probe body = %q, want the unchanged passwd + home checks", body)
			}
		})
	}
}

// --- TS-03: skip-parity via Run (Probe seam integration) ---

// TS-03-04: a skip-parity tool suppresses BOTH parity warnings; the command still runs and the probe
// round-trip still ran (skip-parity mutes warnings, it does not skip the probe).
func TestRunSkipParitySuppressesWarnings(t *testing.T) {
	rp := &recordedProbe{out: "CEXEC_PF passwd missing\nCEXEC_PF home bad\n"}
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Probe = rp.run
	d.Activation = activation(map[string]activationEntry{"kaniko": {Shell: "sh", SkipParityChecks: true}})
	if code := Run(d, []string{"kaniko", "build.sh"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if !rec.called {
		t.Error("exec seam was NOT called for a skip-parity tool")
	}
	if !rp.called {
		t.Error("probe round-trip did NOT run for a skip-parity tool (it still must, for wrapper verification)")
	}
	if strings.Contains(errb.String(), "I have no name!") || strings.Contains(errb.String(), "HOME is unset") {
		t.Errorf("stderr = %q, want NO parity warnings under skip-parity", errb.String())
	}
}

// TS-03-06: a NON-skip-parity tool still emits both parity warnings (regression guard that the
// default path is unchanged).
func TestRunNonSkipParityStillWarns(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Probe = func(context.Context, ProbeRequest) (string, error) {
		return "CEXEC_PF passwd missing\nCEXEC_PF home bad\n", nil
	}
	d.Activation = activation(map[string]activationEntry{"kaniko": {Shell: "sh", SkipParityChecks: false}})
	if code := Run(d, []string{"kaniko", "build.sh"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if !strings.Contains(errb.String(), "I have no name!") || !strings.Contains(errb.String(), "HOME is unset") {
		t.Errorf("stderr = %q, want BOTH parity warnings without skip-parity", errb.String())
	}
}

// TS-03-05: skip-parity does NOT mute the advisory probe-transport-failure warning.
func TestRunSkipParityProbeFailureStillAdvises(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Activation = activation(map[string]activationEntry{"kaniko": {Shell: "sh", SkipParityChecks: true, ActivationWrapper: []string{"/opt/esp/entrypoint.sh"}}})
	d.Probe = func(context.Context, ProbeRequest) (string, error) {
		return "", fmt.Errorf("dial tcp: connection refused")
	}
	if code := Run(d, []string{"kaniko", "build.sh"}); code != 0 {
		t.Fatalf("Run = %d, want 0 (advisory probe failure)", code)
	}
	if !rec.called {
		t.Error("exec seam was NOT called after an advisory probe failure under skip-parity")
	}
	if !strings.Contains(errb.String(), "preflight probe could not run") || !strings.Contains(errb.String(), "NOT verified") {
		t.Errorf("stderr = %q, want the advisory probe-failure warning even under skip-parity", errb.String())
	}
}

// TS-03-03 (via Run): skip-parity does NOT mute the declared-wrapper hard error, and the parity
// warnings stay suppressed even as the hard error fires (exit 255, no real exec).
func TestRunSkipParityWrapperHardErrorFires(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Activation = activation(map[string]activationEntry{"kaniko": {Shell: "sh", SkipParityChecks: true, ActivationWrapper: []string{"/opt/esp/entrypoint.sh"}}})
	d.Probe = func(context.Context, ProbeRequest) (string, error) {
		return "CEXEC_PF passwd missing\nCEXEC_PF home bad\nCEXEC_PF wrapper missing\n", nil
	}
	if code := Run(d, []string{"kaniko", "build.sh"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d (wrapper hard error not muted by skip-parity)", code, exitSetup)
	}
	if rec.called {
		t.Error("exec seam was called despite a declared-wrapper hard error under skip-parity")
	}
	if strings.Contains(errb.String(), "I have no name!") || strings.Contains(errb.String(), "HOME is unset") {
		t.Errorf("stderr = %q, want the parity warnings suppressed even as the hard error fires", errb.String())
	}
	if !strings.Contains(errb.String(), "/opt/esp/entrypoint.sh") || !strings.Contains(errb.String(), "kaniko") {
		t.Errorf("stderr = %q, want the wrapper hard error naming wrapper + tool", errb.String())
	}
}

// --- TS-04: IC-02 exact-key-spelling anchor (verbatim JSON literals) ---

// TS-04-01/02: cexec reads the EXACT controller key spellings shell / skipParityChecks /
// activationWrapper — proven by feeding resolveActivation raw JSON literals (NOT a Go-struct marshal,
// which would hide a key-spelling drift). This is the joined-contract anchor for the off-wire IC-02
// pair whose producer (controller) lives in a different module.
func TestActivationKeySpellingAnchor(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)

	// TS-04-01: the `shell` + `skipParityChecks` keys.
	d.Activation = func() ([]byte, bool) {
		return []byte(`{"kaniko":{"shell":"sh","skipParityChecks":true}}`), true
	}
	if act, err := resolveActivation(d, "kaniko"); err != nil ||
		act.Shell != "sh" || !act.SkipParityChecks || act.Wrapper != nil {
		t.Errorf("resolveActivation(kaniko literal) = (%+v, %v), want {sh true nil} — exact keys shell/skipParityChecks", act, err)
	}

	// TS-04-02: the `activationWrapper` key.
	d.Activation = func() ([]byte, bool) {
		return []byte(`{"esp-idf":{"shell":"bash","activationWrapper":["/opt/esp/entrypoint.sh"]}}`), true
	}
	if act, err := resolveActivation(d, "esp-idf"); err != nil ||
		act.Shell != "bash" || act.SkipParityChecks || !reflect.DeepEqual(act.Wrapper, []string{"/opt/esp/entrypoint.sh"}) {
		t.Errorf("resolveActivation(esp-idf literal) = (%+v, %v), want {bash false [/opt/esp/entrypoint.sh]} — exact key activationWrapper", act, err)
	}
}

// --- helpers ---

// bodyOf extracts the `bash -lc` body (the third Command element) from a plan, asserting the default
// bash shell — the byte-for-byte parity guard every existing no-wrapper/bash test relies on.
func bodyOf(t *testing.T, plan ExecPlan) string {
	t.Helper()
	return bodyOfShell(t, plan, "bash")
}

// bodyOfShell extracts the `<shell> -lc` body (the third Command element) from a plan, asserting the
// resolved per-tool login shell and the -lc form.
func bodyOfShell(t *testing.T, plan ExecPlan, shell string) string {
	t.Helper()
	if len(plan.Command) != 3 || plan.Command[0] != shell || plan.Command[1] != "-lc" {
		t.Fatalf("plan.Command = %v, want [%s -lc <body>]", plan.Command, shell)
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
