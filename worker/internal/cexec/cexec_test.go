package cexec

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"reflect"
	"sort"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/execsock"
)

// --- fakes ---

// recordedExec captures the plan the seam was asked to run and returns a canned status/error.
type recordedExec struct {
	plan   ExecPlan
	called bool
	status execsock.Status
	ret    error
}

func (r *recordedExec) run(plan ExecPlan) (execsock.Status, error) {
	r.called = true
	r.plan = plan
	return r.status, r.ret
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

// absentActivation is the absent-file Activation: no container has a known socket, so every target
// is unreachable.
func absentActivation() ([]byte, bool) { return nil, false }

// socketFor is the exec socket the controller writes for a daemon-bearing container — one per
// container, named for the container it serves.
func socketFor(container string) string { return "/run/kubecoder/exec/" + container + ".sock" }

// defaultActivation is the default Activation seam: the two containers the tests target are
// reachable tool sidecars at every other default (no skip, no wrapper).
func defaultActivation() ([]byte, bool) {
	return activation(map[string]activationEntry{"esp-idf": {}, "kaniko": {}})()
}

// baseDeps builds a Deps wired with a recording exec seam and bytes.Buffer sinks, plus a healthy
// default Probe and a default Activation that makes the tests' targets reachable. Override
// individual seams in the test after the call.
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
		Activation: defaultActivation,
		// The healthy default: env.json loads, so the unreadable-activation arm that drops the restart
		// advice is reached only by a test that says so.
		EnvConfigLoads: func() bool { return true },
		Probe:          healthyProbe,
		Exec:           rec.run,
	}
	return d, &out, &errb
}

// activation is a test helper Activation seam returning the given object-form JSON map bytes with
// ok=true — the IC-02 per-tool object form ({execSocket, skipParityChecks,
// activationWrapper}). An entry that declares no socket gets the one its container would carry, so a
// test only spells the socket out when reachability is what it is about. Well-formed cases marshal
// through activationEntry; the exact controller key spelling is anchored separately by
// TestActivationKeySpellingAnchor with verbatim JSON literals.
func activation(m map[string]activationEntry) func() ([]byte, bool) {
	for container, entry := range m {
		if entry.ExecSocket == "" {
			entry.ExecSocket = socketFor(container)
			m[container] = entry
		}
	}
	data, err := json.Marshal(m)
	if err != nil {
		panic(err)
	}
	return func() ([]byte, bool) { return data, true }
}

// wrapperActivation is a convenience for the wrapper-only tests: a single-container object entry
// declaring just the activation-wrapper argv (skip-parity off).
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
		{"-T forces off, stdin piped, stdout TTY", boolPtr(false), TermState{StdinTTY: false, StdoutTTY: true}, false, false},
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
		// The pod's shared runtime emptyDirs are mounted at the same path in every tool container.
		{"under /tmp", "/tmp/scratch", "/home/coder", "/tmp/scratch", false},
		{"tmp root itself", "/tmp", "/home/coder", "/tmp", false},
		{"under runtime dir", "/run/user/1000/sub", "/home/coder", "/run/user/1000/sub", false},
		{"prefix lookalike not under /tmp", "/tmpfoo", "/home/coder", "/home/coder", true},
		{"another user's runtime dir", "/run/user/1001", "/home/coder", "/home/coder", true},
		// TS-03-03: a dev-container-only path falls back to home with a warning.
		{"dev-only path", "/usr/local/share", "/home/coder", "/home/coder", true},
		{"prefix lookalike not under home", "/home/coder-evil", "/home/coder", "/home/coder", true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			target, warn := decideCwd(c.pwd, c.home, "/run/user/1000", "esp-idf")
			if target != c.wantTarget {
				t.Errorf("target = %q, want %q", target, c.wantTarget)
			}
			if (warn != "") != c.wantWarn {
				t.Errorf("warn = %q, wantWarn = %v", warn, c.wantWarn)
			}
		})
	}
}

// TS-03-01: the mirrored cwd is a REQUEST FIELD the daemon applies natively — it is not a `cd`
// clause in the body any more, and the body carries only the quoted command.
func TestPlanCarriesTheMirroredCwdNatively(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if rec.plan.Dir != "/work/proj" {
		t.Errorf("plan.Dir = %q, want the mirrored cwd", rec.plan.Dir)
	}
	body := bodyOf(t, rec.plan)
	// Each command argv element is single-quoted (argv-exact, D214); nothing else is in the body.
	if body != "'idf.py' 'build'" {
		t.Errorf("body = %q, want %q", body, "'idf.py' 'build'")
	}
	if strings.Contains(body, "cd ") {
		t.Errorf("body = %q still carries a cd clause — the cwd travels as a request field", body)
	}
}

// TS-03-03: a dev-only cwd warns on stderr and runs from home, command still composes.
func TestPlanDevOnlyCwdWarns(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Pwd = "/usr/local/share"
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if rec.plan.Dir != "/home/coder" {
		t.Errorf("plan.Dir = %q, want the home fallback", rec.plan.Dir)
	}
	if body := bodyOf(t, rec.plan); body != "'ls'" {
		t.Errorf("body = %q, want just the quoted command", body)
	}
	if !strings.Contains(errb.String(), "/usr/local/share") || !strings.Contains(errb.String(), "running from /home/coder") {
		t.Errorf("stderr = %q, want a cwd-fallback warning", errb.String())
	}
}

// A cwd carrying shell metacharacters — os.Getwd() returns a hostile directory name verbatim —
// crosses as an opaque request field and reaches the body NOWHERE. Under the retired transport it
// was a single-quoted `cd` operand, one quoting bug away from injecting into the `-lc` body; the
// native field removes the class rather than escaping it (R5/D031).
func TestMetacharacterCwdNeverReachesTheBody(t *testing.T) {
	// A directory name carrying every dangerous shell metacharacter, under /work (so it is
	// mirrored verbatim, not the home fallback). A newline is included to defeat naive line splits.
	evil := "/work/proj; rm -rf ~ #$(id)&`whoami`\nls"
	for _, form := range []struct {
		name string
		argv []string
		want string // the body, in full
	}{
		{"command form", []string{"esp-idf", "idf.py", "build"}, "'idf.py' 'build'"},
		{"script form", []string{"esp-idf", "-s"}, "echo scripted\n"},
	} {
		t.Run(form.name, func(t *testing.T) {
			rec := &recordedExec{}
			d, _, _ := baseDeps(rec)
			d.Pwd = evil
			d.Stdin = strings.NewReader("echo scripted\n")
			if code := Run(d, form.argv); code != 0 {
				t.Fatalf("Run = %d, want 0", code)
			}
			if rec.plan.Dir != evil {
				t.Errorf("plan.Dir = %q, want the hostile cwd verbatim %q", rec.plan.Dir, evil)
			}
			body := bodyOf(t, rec.plan)
			if body != form.want {
				t.Errorf("body = %q, want exactly %q", body, form.want)
			}
			// Falsifiable: no fragment of the hostile path is in the shell text at all — not quoted,
			// not escaped, not present.
			for _, fragment := range []string{"rm -rf", "$(id)", "whoami"} {
				if strings.Contains(body, fragment) {
					t.Errorf("body = %q carries the cwd fragment %q — the cwd must never reach shell text", body, fragment)
				}
			}
		})
	}
}

// TS-01-02 / WK-01 / D214: argv boundaries are PRESERVED — `cexec c idf.py build` and
// `cexec c 'idf.py build'` are now DIFFERENT commands (two argv words vs one), the exact opposite
// of the retired ssh-style flattening. The old equivalence was the root of the silent-collapse
// trap (the slice 126 field report); its death is the feature.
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

// D214: the field-report incident shapes round-trip exactly — `sh -c 'exit 7'` ships as three
// quoted argv words (the remote shell re-parses them back to [sh -c "exit 7"]), and an argument
// carrying quotes, spaces, newlines, or an empty string survives via quoteArgv.
func TestQuoteArgvRoundTripShapes(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	if code := Run(d, []string{"esp-idf", "sh", "-c", "exit 7"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if body := bodyOf(t, rec.plan); body != "'sh' '-c' 'exit 7'" {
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
	// cwd-mirroring still applies (A3) — as a request field, not a `cd` line ahead of the script.
	if rec.plan.Dir != "/work/proj" {
		t.Errorf("plan.Dir = %q, want the mirrored cwd", rec.plan.Dir)
	}
	if body := bodyOf(t, rec.plan); body != "echo hello\nidf.py build\n" {
		t.Errorf("body = %q, want the stdin script verbatim", body)
	}
	// stdin is NOT attached — it was already consumed into the body.
	if rec.plan.Stdin {
		t.Errorf("plan.Stdin = true, want false for the -s form (stdin already read)")
	}
}

// The command form DOES attach the caller's own stdin (a piped command or a PTY).
func TestCommandFormAttachesStdin(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	if code := Run(d, []string{"esp-idf", "cat"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if !rec.plan.Stdin {
		t.Errorf("plan.Stdin = false, want true for the command form")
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
	keys := keySet(rec.plan.Env)
	for _, k := range []string{"TERM", "HOME", "GH_TOKEN"} {
		if !keys[k] {
			t.Errorf("plan.Env missing %s: %v", k, rec.plan.Env)
		}
	}
	if keys["PATH"] {
		t.Errorf("plan.Env leaked a denied bookkeeping var (PATH): %v", rec.plan.Env)
	}
}

// TS-02-02 / WK-01 / R7: the mirrored env travels as REQUEST FIELDS the daemon applies natively —
// HOME + terminal/locale + the surviving secret (GH_TOKEN) are in plan.Env, a denied bookkeeping var
// (PATH) and every KUBECODER_* platform var (delivered natively — slice 088, including the
// ambient-only KUBECODER_SESSION_NAME) are not, and NOTHING of the mirror reaches the `-lc` body,
// which is what keeps every mirrored value off the tool process's argv.
func TestPlanCarriesMirroredEnvNativelyAndNeverInTheBody(t *testing.T) {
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
	want := []string{"GH_TOKEN=ghp_secret", "HOME=/home/coder", "LANG=en_US.UTF-8", "TERM=xterm"}
	if !reflect.DeepEqual(rec.plan.Env, want) {
		t.Errorf("plan.Env = %v, want EXACTLY %v (PATH denied, the KUBECODER_* block dropped)", rec.plan.Env, want)
	}
	body := bodyOf(t, rec.plan)
	if body != "'idf.py' 'build'" {
		t.Errorf("body = %q, want only the quoted command", body)
	}
	// Falsifiable, and the whole point of the transport: no mirrored NAME, VALUE or `export` keyword
	// is anywhere in the shell text — a secret in the body would be a secret on /proc/<pid>/cmdline.
	for _, unwanted := range []string{"export", "TERM", "LANG", "HOME", "GH_TOKEN", "ghp_secret", "en_US.UTF-8"} {
		if strings.Contains(body, unwanted) {
			t.Errorf("body = %q carries %q — the mirror must never be rendered into shell text", body, unwanted)
		}
	}
}

// A malformed env KEY (a non-POSIX name) is DROPPED by the POSIX-name guard, which runs BEFORE both
// the KUBECODER_ prefix exclusion and the denylist — including for a malformed KUBECODER_-prefixed
// key, which the guard drops FIRST. The guard's original job was keeping shell out of the retired
// `export KEY=…` clause; mirror MEMBERSHIP is deliberately unchanged by the transport swap, so it
// still gates every key.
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
}

// End-to-end: a malformed env key is dropped, a metacharacter-bearing VALUE crosses VERBATIM (no
// quoting, because nothing renders it into shell), and neither reaches the `-lc` body.
func TestHostileEnvCrossesAsDataNotShell(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	d.Env = map[string]string{
		"LC_evil; echo PWNED": "x",                  // malformed KEY — dropped
		"LC_CTYPE":            "$(touch /tmp/pwn)`", // metacharacter VALUE — crosses as data
		"TERM":                "xterm",
	}
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	want := []string{"LC_CTYPE=$(touch /tmp/pwn)`", "TERM=xterm"}
	if !reflect.DeepEqual(rec.plan.Env, want) {
		t.Errorf("plan.Env = %v, want EXACTLY %v (the value verbatim, the malformed key gone)", rec.plan.Env, want)
	}
	if body := bodyOf(t, rec.plan); body != "'idf.py' 'build'" {
		t.Errorf("body = %q, want only the quoted command — no env of any shape reaches shell text", body)
	}
}

// --- TS-05: exit-code / transport / setup error mapping ---

func TestExitMapping(t *testing.T) {
	cases := []struct {
		name     string
		status   execsock.Status
		ret      error
		wantCode int
		wantErr  string // substring required on stderr (empty = none required)
	}{
		// TS-05-01..03: the remote status passes through verbatim.
		{name: "success", wantCode: 0},
		{name: "remote exit 1 passthrough", status: execsock.Status{Code: 1}, wantCode: 1},
		{name: "remote exit 42 passthrough", status: execsock.Status{Code: 42}, wantCode: 42},
		// A signal-killed remote command reports 128+N, the way a shell reports one.
		{name: "remote SIGKILL -> 137", status: execsock.Status{Signaled: true, Signal: 9}, wantCode: 137},
		// TS-05-04: a socket transport failure keeps 125 AND its distinguishing stderr line, so it is
		// never mistaken for a remote command that happened to exit 125.
		{name: "transport error -> 125 + distinguisher", ret: fmt.Errorf("EOF"), wantCode: exitTransport, wantErr: "could not reach the esp-idf tool"},
		// A connection lost under a running command is the same class under its own line.
		{name: "connection lost -> 125 + its own line", ret: &ConnectionLost{Err: fmt.Errorf("EOF")}, wantCode: exitTransport, wantErr: "the connection to the esp-idf tool container was lost"},
		// The daemon REFUSING the request is cexec's own setup class…
		{name: "daemon refusal -> 255", ret: &execsock.Failure{Reason: execsock.FailSetup, Message: "exec request carries no command"}, wantCode: exitSetup, wantErr: "carries no command"},
		// …while a command that could not START keeps the remote-command-failure class it had when
		// the cwd travelled as a `cd '<t>' && …` clause (the ruling).
		{name: "start failure -> 1, not 255", ret: &execsock.Failure{Reason: execsock.FailStart, Message: "chdir /work/gone: no such file or directory"}, wantCode: exitStart, wantErr: "no such file or directory"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			rec := &recordedExec{status: c.status, ret: c.ret}
			d, _, errb := baseDeps(rec)
			code := Run(d, []string{"esp-idf", "cmd"})
			if code != c.wantCode {
				t.Errorf("Run = %d, want %d", code, c.wantCode)
			}
			if c.wantErr != "" && !strings.Contains(errb.String(), c.wantErr) {
				t.Errorf("stderr = %q, want it to contain %q", errb.String(), c.wantErr)
			}
			if c.ret == nil && errb.Len() != 0 {
				t.Errorf("stderr = %q, want nothing said about a command that simply ran", errb.String())
			}
			if c.wantCode != exitTransport && (strings.Contains(errb.String(), "could not reach") || strings.Contains(errb.String(), "was lost")) {
				t.Errorf("stderr = %q, must NOT inject a transport line for a non-transport result", errb.String())
			}
		})
	}
}

// Slice 253 R1: the two transport failures are told apart by the socket's own phase. A connection
// lost after the command started says the loss was abrupt and needs looking into, and sends the
// reader to `kc env describe` with no restart advice. A tool never reached names `kc env describe`
// ahead of the restart. Both are cexec's own lines, carry the transport's error and exit 125, and
// neither names a cause.
func TestTransportFailureLinesAreToldApart(t *testing.T) {
	run := func(t *testing.T, ret error) string {
		t.Helper()
		rec := &recordedExec{ret: ret}
		d, _, errb := baseDeps(rec)
		if code := Run(d, []string{"esp-idf", "cmd"}); code != exitTransport {
			t.Fatalf("Run = %d, want %d", code, exitTransport)
		}
		got := errb.String()
		if !strings.HasPrefix(got, "cexec: ") || strings.Count(got, "\n") != 1 {
			t.Errorf("stderr = %q, want exactly one line of cexec's own", got)
		}
		if !strings.Contains(got, "esp-idf") || !strings.Contains(got, "read unix @->exec.sock: connection reset by peer") {
			t.Errorf("stderr = %q, want it to name the tool and carry the transport's own error", got)
		}
		for _, cause := range []string{"OOM", "memory", "killed", "crash"} {
			if strings.Contains(got, cause) {
				t.Errorf("stderr = %q, must not name a cause (%q): the socket carries none", got, cause)
			}
		}
		return got
	}
	transportErr := fmt.Errorf("read unix @->exec.sock: connection reset by peer")

	t.Run("lost after the command started", func(t *testing.T) {
		got := run(t, &ConnectionLost{Err: transportErr})
		for _, want := range []string{"was lost while the command was running", "abrupt", "needs looking into", "`kc env describe`"} {
			if !strings.Contains(got, want) {
				t.Errorf("stderr = %q, want it to contain %q", got, want)
			}
		}
		for _, unwanted := range []string{"kc env restart", "could not reach"} {
			if strings.Contains(got, unwanted) {
				t.Errorf("stderr = %q, must not contain %q", got, unwanted)
			}
		}
	})

	t.Run("never reached", func(t *testing.T) {
		got := run(t, transportErr)
		if !strings.Contains(got, "could not reach the esp-idf tool") || strings.Contains(got, "was lost") {
			t.Errorf("stderr = %q, want the never-reached line and not the lost one", got)
		}
		describe, restart := strings.Index(got, "`kc env describe`"), strings.Index(got, "`kc env restart`")
		if describe < 0 || restart < 0 || describe > restart {
			t.Errorf("stderr = %q, want `kc env describe` named ahead of `kc env restart`", got)
		}
	})

	// A wrapped marker is still the lost case: the split reads the error chain, not its outer type.
	t.Run("lost, wrapped", func(t *testing.T) {
		got := run(t, fmt.Errorf("exec: %w", &ConnectionLost{Err: transportErr}))
		if !strings.Contains(got, "was lost while the command was running") {
			t.Errorf("stderr = %q, want the lost line", got)
		}
	})
}

// R1/R2: an activation channel cexec cannot read says nothing about the name it was given, so every
// shape of that failure refuses as an environment fault — the tool should be available — rather than
// as an unknown name. But WHICH fault is the diagnosis the operator needs, so the three shapes the
// rulings name are told apart in cexec's own vocabulary, and `kc env restart` is advised only where
// it can actually run. Successor to the single-message test and to the per-shape setup-error tests
// (TS-03-04 malformed, Minor-5 0-byte, TS-02-07 the old array form).
func TestActivationFaultsAreToldApart(t *testing.T) {
	type faultCase struct {
		name       string
		activation func() ([]byte, bool)
		envLoads   bool
		wantSaid   []string
		wantUnsaid []string
		// wantProbes is how many times the env.json probe may be consulted: the read-vs-parse split is
		// decided without it, so a file that read is diagnosed on its own.
		wantProbes int
	}

	var cases []faultCase
	// A file that READS but does not parse — malformed, 0-byte, or the retired array form — is the
	// same fault whatever env.json does: the environment wrote something cexec cannot read, and
	// env.json is untouched by that, so the restart advice survives.
	for _, g := range []struct {
		name string
		data string
	}{
		{"malformed JSON", `{bad`},
		{"present but 0-byte file", ``},
		{"old array-form value", `{"esp-idf":["/opt/esp/entrypoint.sh"]}`},
	} {
		data := []byte(g.data)
		act := func() ([]byte, bool) { return data, true }
		for _, envLoads := range []bool{true, false} {
			name := g.name
			if !envLoads {
				name += ", env config also broken"
			}
			cases = append(cases, faultCase{
				name:       name,
				activation: act,
				envLoads:   envLoads,
				wantSaid:   []string{"wrote a list of its tools that cannot be read", "kc env restart"},
				wantUnsaid: []string{"cannot report which tools"},
			})
		}
	}
	cases = append(cases,
		// Unreadable file, env.json still loads: a partial projection. `kc env restart` resolves its env
		// id through that same loader, so the advice runs and stays.
		faultCase{
			name:       "unreadable file, env config loads",
			activation: absentActivation,
			envLoads:   true,
			wantSaid:   []string{"cannot report which tools it has", "kc env restart"},
			wantUnsaid: []string{"wrote a list of its tools", "repaired from outside"},
			wantProbes: 1,
		},
		// Neither loads: `kc env restart` would answer `cannot load env config`, so the advice is dead
		// and no command is offered. The message claims no physical cause — not that the file, the mount
		// or the projection is missing — only what can and cannot be done from inside this environment,
		// which stays true under controller/worker key skew.
		faultCase{
			name:       "unreadable file, env config does not load",
			activation: absentActivation,
			envLoads:   false,
			wantSaid:   []string{"cannot report which tools it has", "cannot be restarted from inside itself", "repaired from outside"},
			wantUnsaid: []string{"kc env restart", "wrote a list of its tools", "missing", "not there"},
			wantProbes: 1,
		},
	)

	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			rec := &recordedExec{}
			d, _, errb := baseDeps(rec)
			d.Activation = c.activation
			var probes int
			d.EnvConfigLoads = func() bool { probes++; return c.envLoads }
			var probed bool
			d.Probe = func(context.Context, ProbeRequest) (string, error) { probed = true; return "", nil }
			if code := Run(d, []string{"esp-idf", "ls"}); code != exitSetup {
				t.Fatalf("Run = %d, want %d", code, exitSetup)
			}
			if rec.called || probed {
				t.Error("an unreadable activation channel must fail before anything dials a socket")
			}
			if probes != c.wantProbes {
				t.Errorf("env-config probe consulted %d times, want %d", probes, c.wantProbes)
			}
			got := errb.String()
			if !strings.Contains(got, `"esp-idf"`) || !strings.Contains(got, "should be available") ||
				!strings.Contains(got, "fault in the environment") {
				t.Errorf("stderr = %q, want it to name the tool, say it should be available and blame the environment", got)
			}
			for _, want := range c.wantSaid {
				if !strings.Contains(got, want) {
					t.Errorf("stderr = %q, want it to contain %q", got, want)
				}
			}
			for _, unwanted := range c.wantUnsaid {
				if strings.Contains(got, unwanted) {
					t.Errorf("stderr = %q, must not contain %q", got, unwanted)
				}
			}
			assertNoInternalNouns(t, got)
		})
	}
}

// R1 case 2: the channel answered and this name is not among its tools. cexec says the tool is not
// available, names the ones that are (from the same map, already read), and carries the restart
// hint — without explaining how to add a tool. An entry carrying every other setting but no socket
// is the same answer: the socket IS reachability.
func TestUnknownToolNamesTheToolsThatAreAvailable(t *testing.T) {
	cases := []struct {
		name       string
		activation func() ([]byte, bool)
		wantList   string
	}{
		{"name not in the map", activation(map[string]activationEntry{"kaniko": {}, "frontend": {}}), "frontend, kaniko"},
		// A socket-less entry is refused AND withheld from the list — a name cexec will not run is
		// not a name it offers.
		{"entry with no exec socket", func() ([]byte, bool) {
			return []byte(`{"esp-idf":{"skipParityChecks":false},"kaniko":{"execSocket":"/run/kubecoder/exec/kaniko.sock"}}`), true
		}, "kaniko"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			rec := &recordedExec{}
			d, _, errb := baseDeps(rec)
			var reads int
			d.Activation = func() ([]byte, bool) { reads++; return c.activation() }
			var probed bool
			d.Probe = func(context.Context, ProbeRequest) (string, error) { probed = true; return "", nil }
			if code := Run(d, []string{"esp-idf", "ls"}); code != exitSetup {
				t.Fatalf("Run = %d, want %d", code, exitSetup)
			}
			if rec.called || probed {
				t.Error("an unavailable tool must fail before anything dials a socket")
			}
			// V06: the whole answer comes off the one activation read — no second lookup of any kind.
			if reads != 1 {
				t.Errorf("activation seam read %d times, want exactly 1 — the available list is free off the same read", reads)
			}
			got := errb.String()
			if !strings.Contains(got, `tool "esp-idf" is not available`) {
				t.Errorf("stderr = %q, want it to say the tool is not available", got)
			}
			if !strings.Contains(got, "the tools it has are: "+c.wantList) {
				t.Errorf("stderr = %q, want it to name the available tools as %q, sorted", got, c.wantList)
			}
			if !strings.Contains(got, ".kubecoder/config.yaml") || !strings.Contains(got, "kc env restart") {
				t.Errorf("stderr = %q, want the unconditional restart hint", got)
			}
			assertNoInternalNouns(t, got)
		})
	}
}

// V05: an environment whose activation map is empty is recovery mode, which parseActivation accepts
// as a valid `{}`. The refusal has to read as a sentence rather than trail an empty list.
func TestUnknownToolInAnEmptyEnvironmentReadsSensibly(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Activation = func() ([]byte, bool) { return []byte(`{}`), true }
	if code := Run(d, []string{"esp-idf", "ls"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d", code, exitSetup)
	}
	got := errb.String()
	if !strings.Contains(got, "it has no tools at all") {
		t.Errorf("stderr = %q, want the no-tools wording rather than an empty list", got)
	}
	if strings.Contains(got, "are: ;") || strings.Contains(got, "are: \n") {
		t.Errorf("stderr = %q, want no empty list trailing the message", got)
	}
	if !strings.Contains(got, "kc env restart") {
		t.Errorf("stderr = %q, want the restart hint carried here too", got)
	}
	assertNoInternalNouns(t, got)
}

// V03: neither R1 message may report the internal symptom — the card asks for "no mention of
// container or whatnot", and the mechanism (an exec socket, a pod, an activation file, a JSON parse)
// is nothing the person at the prompt can act on.
func assertNoInternalNouns(t *testing.T, msg string) {
	t.Helper()
	for _, noun := range []string{"container", "socket", "pod", "JSON", "sidecar", "activation"} {
		if strings.Contains(msg, noun) {
			t.Errorf("stderr = %q, must not name the internal %q", msg, noun)
		}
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

// The resolved plan carries the target and the socket it resolved from the activation channel — the
// only thing either side needs, since the socket is named for the container it serves.
func TestPlanCarriesTheTargetAndItsSocket(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if rec.plan.Container != "esp-idf" || rec.plan.Socket != socketFor("esp-idf") {
		t.Errorf("plan target = (container %q, socket %q), want (esp-idf, %s)",
			rec.plan.Container, rec.plan.Socket, socketFor("esp-idf"))
	}
	want := []string{"bash", "-lc", "'ls'"}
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
	m, err := parseActivation([]byte(`{"esp-idf":{"execSocket":"/run/kubecoder/exec/esp-idf.sock","skipParityChecks":false,"activationWrapper":["/opt/esp/entrypoint.sh","--x"]}}`))
	if err != nil {
		t.Fatalf("parseActivation(present) err = %v", err)
	}
	got := m["esp-idf"]
	if got.ExecSocket != "/run/kubecoder/exec/esp-idf.sock" || got.SkipParityChecks ||
		!reflect.DeepEqual(got.ActivationWrapper, []string{"/opt/esp/entrypoint.sh", "--x"}) {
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

// TS-02: resolveActivation reads the per-tool object value into a toolActivation
// (socket/skip/wrapper), with an error on every unreachable-target shape and on a malformed/array
// value.
func TestResolveActivation(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)

	// TS-02-01: present object with socket/skip/wrapper → resolved verbatim.
	d.Activation = activation(map[string]activationEntry{
		"kaniko": {ExecSocket: "/kubecoderenvtools/var/exec.sock", SkipParityChecks: true, ActivationWrapper: []string{"/w"}},
	})
	if act, err := resolveActivation(d, "kaniko"); err != nil ||
		act.Socket != "/kubecoderenvtools/var/exec.sock" || !act.SkipParityChecks ||
		!reflect.DeepEqual(act.Wrapper, []string{"/w"}) {
		t.Errorf("resolveActivation(present) = (%+v, %v), want {…var/exec.sock true [/w]}", act, err)
	}

	// TS-02-02: an entry declaring nothing but a socket resolves to that socket, skip off and a nil
	// wrapper — there is nothing left to default.
	d.Activation = activation(map[string]activationEntry{"kaniko": {SkipParityChecks: true}})
	if act, err := resolveActivation(d, "kaniko"); err != nil ||
		act.Socket != socketFor("kaniko") || !act.SkipParityChecks || act.Wrapper != nil {
		t.Errorf("resolveActivation(socket only) = (%+v, %v), want {…kaniko.sock true nil}", act, err)
	}

	// TS-02-03: present map without the target key → R1 case 2, not defaults.
	if _, err := resolveActivation(d, "other"); err == nil || !strings.Contains(err.Error(), "not available") {
		t.Errorf("resolveActivation(missing key) err = %v, want the not-available error", err)
	}

	// TS-02-04: absent/unreadable file (ok=false) → R1 case 1: the environment cannot answer at all.
	d.Activation = absentActivation
	if _, err := resolveActivation(d, "kaniko"); err == nil || !strings.Contains(err.Error(), "cannot report which tools") {
		t.Errorf("resolveActivation(absent) err = %v, want the environment-fault error", err)
	}

	// malformed present file → an environment fault too, under its own wording: the environment wrote
	// a tool list it cannot read, which is a different diagnosis from the list not being there.
	d.Activation = func() ([]byte, bool) { return []byte(`{bad`), true }
	if _, err := resolveActivation(d, "kaniko"); err == nil || !strings.Contains(err.Error(), "wrote a list of its tools") {
		t.Errorf("resolveActivation(malformed) err = %v, want the unreadable-list error", err)
	}

	// TS-02-07: an old array-form value → error (clean break, no dual-format tolerance).
	d.Activation = func() ([]byte, bool) { return []byte(`{"esp-idf":["/w"]}`), true }
	if _, err := resolveActivation(d, "esp-idf"); err == nil {
		t.Error("resolveActivation(old array form) err = nil, want a type error (clean break)")
	}
}

// Containers (shell completion) and the not-available message read the same list, so a name a user
// can complete is a name cexec will run: a socket-less entry is offered by neither, and every way
// the read can fail is ok=false rather than a partial list.
func TestContainers(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)

	d.Activation = func() ([]byte, bool) {
		return []byte(`{"kaniko":{"execSocket":"/run/kubecoder/exec/kaniko.sock"},"esp-idf":{"skipParityChecks":true}}`), true
	}
	got, ok := Containers(d)
	if !ok || !reflect.DeepEqual(got, []string{"kaniko"}) {
		t.Errorf("Containers = (%v, %v), want ([kaniko], true) — the socket-less entry is not a target", got, ok)
	}

	d.Activation = absentActivation
	if got, ok := Containers(d); ok || got != nil {
		t.Errorf("Containers(absent) = (%v, %v), want (nil, false)", got, ok)
	}

	d.Activation = func() ([]byte, bool) { return []byte(`{bad`), true }
	if got, ok := Containers(d); ok || got != nil {
		t.Errorf("Containers(malformed) = (%v, %v), want (nil, false)", got, ok)
	}
}

// --- TS-04: activation-wrapper prepend (assembleBody / wrapperPrefix) ---

// TS-04-01: the wrapper is prepended to the command, and it is now the whole body — the environment
// and the cwd are applied before the login shell starts, so the wrapper's activation still runs
// after them and still ahead of the command.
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
	want := "'/opt/esp/entrypoint.sh' 'idf.py' 'build'"
	if body != want {
		t.Errorf("body = %q\nwant %q", body, want)
	}
	if rec.plan.Dir != "/work/proj" || !reflect.DeepEqual(rec.plan.Env, []string{"TERM=xterm"}) {
		t.Errorf("plan = (dir %q, env %v), want the cwd + mirror carried as request fields", rec.plan.Dir, rec.plan.Env)
	}
}

// A bare `cexec <container>` opens the login shell (the ssh reading): the body is the quoted shell
// and nothing else, the caller's stdin is attached, and the PTY decision is the unchanged default —
// no PTY with piped streams, a PTY at a terminal.
func TestBareContainerOpensTheLoginShell(t *testing.T) {
	rec := &recordedExec{}
	d, out, errb := baseDeps(rec)
	if code := Run(d, []string{"esp-idf"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	if body := bodyOf(t, rec.plan); body != "'bash'" {
		t.Errorf("body = %q, want the quoted login shell", body)
	}
	if !rec.plan.Stdin {
		t.Error("plan.Stdin = false, want the caller's stdin attached to the shell")
	}
	if rec.plan.TTY {
		t.Error("plan.TTY = true with piped streams, want the unchanged default")
	}
	if out.Len() != 0 || errb.Len() != 0 {
		t.Errorf("out = %q, err = %q, want no cexec output of its own", out.String(), errb.String())
	}

	// At a terminal the same invocation gets a PTY — decidePTY is untouched.
	rec2 := &recordedExec{}
	d2, _, _ := baseDeps(rec2)
	d2.Term = func() TermState { return TermState{StdinTTY: true, StdoutTTY: true} }
	if code := Run(d2, []string{"esp-idf"}); code != 0 {
		t.Fatalf("interactive Run = %d, want 0", code)
	}
	if !rec2.plan.TTY {
		t.Error("interactive bare invocation: plan.TTY = false, want a PTY")
	}
}

// A declared activation wrapper composes with the defaulted shell, so a bare invocation runs the
// wrapper AROUND the shell instead of the wrapper alone.
func TestBareContainerWithWrapperWrapsTheShell(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Activation = wrapperActivation("esp-idf", "/opt/esp/entrypoint.sh")
	if code := Run(d, []string{"esp-idf"}); code != 0 {
		t.Fatalf("Run = %d, want 0", code)
	}
	want := "'/opt/esp/entrypoint.sh' 'bash'"
	if body := bodyOf(t, rec.plan); body != want {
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
	want := "'my wrapper' '--flag' 'a'\\''b' 'idf.py' 'build'"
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
	want := "'/opt/esp/entrypoint.sh' bash -s <<'" + heredocSentinel + "'\necho hi\nidf.py build\n\n" + heredocSentinel
	if body != want {
		t.Errorf("body = %q\nwant %q", body, want)
	}
	if rec.plan.Stdin {
		t.Error("plan.Stdin = true, want false for the -s wrapper form (stdin already read)")
	}
}

// TS-04-04: with NO wrapper declared the body is the bare command / the bare script (both forms).
func TestBodyNoWrapperUnchanged(t *testing.T) {
	// command form
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)
	d.Pwd = "/work/proj"
	if code := Run(d, []string{"esp-idf", "idf.py", "build"}); code != 0 {
		t.Fatalf("command Run = %d, want 0", code)
	}
	if body := bodyOf(t, rec.plan); body != "'idf.py' 'build'" {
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
	if body := bodyOf(t, rec2.plan); body != "echo hi\n" {
		t.Errorf("-s body = %q, want the unchanged no-wrapper -s body", body)
	}
}

// --- TS-05: preflight pure layer (probeBody / parseProbe / interpretPreflight) ---

// TS-05-01: probeBody checks passwd + HOME, carries NO export prefix of its own (HOME rides the
// request), and only includes the `command -v` wrapper check when a wrapper argv0 is given (quoted).
func TestProbeBody(t *testing.T) {
	withWrapper := probeBody("/opt/esp/entrypoint.sh")
	if strings.Contains(withWrapper, "export ") {
		t.Errorf("probeBody = %q, want no export clause — the probe's HOME is an ordinary request variable", withWrapper)
	}
	for _, want := range []string{"getent passwd", "CEXEC_PF passwd", "CEXEC_PF home", "command -v -- '/opt/esp/entrypoint.sh'", "CEXEC_PF wrapper"} {
		if !strings.Contains(withWrapper, want) {
			t.Errorf("probeBody = %q, want it to contain %q", withWrapper, want)
		}
	}
	noWrapper := probeBody("")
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

// TS-06-07: the probe rides the same transport as the real command — same socket, same `bash -lc`
// shell — and its request carries HOME ALONE, NOT the real command's full mirror.
// The absence of a representative non-HOME var (TERM) and of a secret-shaped one (GH_TOKEN) from the
// probe is the security value of the narrowing; the `command -v` check for the declared argv0 is
// still present.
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
	if rp.req.Socket != socketFor("esp-idf") {
		t.Errorf("probe socket = %q, want the resolved target's %q", rp.req.Socket, socketFor("esp-idf"))
	}
	if len(rp.req.Command) != 3 || rp.req.Command[0] != "bash" || rp.req.Command[1] != "-lc" {
		t.Fatalf("probe Command = %v, want [bash -lc <body>]", rp.req.Command)
	}
	// The probe's request carries HOME and ONLY HOME.
	if !reflect.DeepEqual(rp.req.Env, []string{"HOME=/home/coder"}) {
		t.Errorf("probe Env = %v, want exactly [HOME=/home/coder]", rp.req.Env)
	}
	// The real command still mirrors the full set — so this proves the probe was NARROWED relative to
	// the real run, not that the mirror itself shrank.
	realEnv := keySet(rec.plan.Env)
	if !realEnv["TERM"] || !realEnv["GH_TOKEN"] {
		t.Fatalf("real plan.Env = %v, want it to still carry TERM + the secret (mirror unchanged)", rec.plan.Env)
	}
	// The security value of the narrowing: neither a representative non-HOME var nor a secret-shaped
	// one appears anywhere in the probe — request or body.
	probe := rp.req.Command[2]
	for _, unwanted := range []string{"TERM", "GH_TOKEN", "ghp_secret"} {
		if strings.Contains(probe, unwanted) {
			t.Errorf("probe body = %q leaked %q — the probe carries HOME only", probe, unwanted)
		}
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

// --- the login shell at all three assembly sites (V36) ---

// Every tool container's command runs under `bash -lc`, whatever the activation channel says: the
// real command, the inner `-s` shell of the wrapper heredoc, and the preflight probe. The fixture
// feeds a raw entry still carrying the retired `shell` key an older composer writes — the parse is
// non-strict, so a stale key is ignored rather than honoured or rejected, which is what lets the
// worker and composer halves of the removal land in either order.
func TestLoginShellIsAlwaysBash(t *testing.T) {
	staleEntry := func() ([]byte, bool) {
		return []byte(`{"kaniko":{"execSocket":"/kubecoderenvtools/var/exec.sock","shell":"sh"}}`), true
	}

	t.Run("command form", func(t *testing.T) {
		rec := &recordedExec{}
		d, _, _ := baseDeps(rec)
		d.Pwd = "/work/proj"
		d.Activation = staleEntry
		if code := Run(d, []string{"kaniko", "build.sh", "--context=/work/x"}); code != 0 {
			t.Fatalf("Run = %d, want 0", code)
		}
		want := []string{"bash", "-lc", "'build.sh' '--context=/work/x'"}
		if !reflect.DeepEqual(rec.plan.Command, want) {
			t.Errorf("plan.Command = %v, want %v", rec.plan.Command, want)
		}
	})

	// The inner `-s` shell of the wrapper heredoc is `bash` too, written literally and unquoted
	// (non-login — the login property is the outer `bash -lc`).
	t.Run("inner script shell", func(t *testing.T) {
		rec := &recordedExec{}
		d, _, _ := baseDeps(rec)
		d.Pwd = "/work/proj"
		d.Stdin = strings.NewReader("echo hi\nidf.py build\n")
		d.Activation = wrapperActivation("esp-idf", "/opt/esp/entrypoint.sh")
		if code := Run(d, []string{"esp-idf", "-s"}); code != 0 {
			t.Fatalf("Run = %d, want 0", code)
		}
		want := "'/opt/esp/entrypoint.sh' bash -s <<'" + heredocSentinel + "'\necho hi\nidf.py build\n\n" + heredocSentinel
		if body := bodyOf(t, rec.plan); body != want {
			t.Errorf("body = %q\nwant %q", body, want)
		}
	})

	t.Run("preflight probe", func(t *testing.T) {
		rp := &recordedProbe{out: "CEXEC_PF passwd ok\nCEXEC_PF home ok\n"}
		rec := &recordedExec{}
		d, _, _ := baseDeps(rec)
		d.Probe = rp.run
		d.Activation = staleEntry
		if code := Run(d, []string{"kaniko", "build.sh"}); code != 0 {
			t.Fatalf("Run = %d, want 0", code)
		}
		if !rp.called {
			t.Fatal("probe seam was not called")
		}
		if len(rp.req.Command) != 3 || rp.req.Command[0] != "bash" || rp.req.Command[1] != "-lc" {
			t.Errorf("probe Command = %v, want [bash -lc <body>]", rp.req.Command)
		}
		// The probe body itself is unchanged (the passwd + home sentinels are still emitted).
		body := rp.req.Command[2]
		if !strings.Contains(body, "CEXEC_PF passwd") || !strings.Contains(body, "CEXEC_PF home") {
			t.Errorf("probe body = %q, want the unchanged passwd + home checks", body)
		}
	})
}

// --- TS-03: skip-parity via Run (Probe seam integration) ---

// TS-03-04: a skip-parity tool suppresses BOTH parity warnings; the command still runs and the probe
// round-trip still ran (skip-parity mutes warnings, it does not skip the probe).
func TestRunSkipParitySuppressesWarnings(t *testing.T) {
	rp := &recordedProbe{out: "CEXEC_PF passwd missing\nCEXEC_PF home bad\n"}
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Probe = rp.run
	d.Activation = activation(map[string]activationEntry{"kaniko": {SkipParityChecks: true}})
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
	d.Activation = activation(map[string]activationEntry{"kaniko": {SkipParityChecks: false}})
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
	d.Activation = activation(map[string]activationEntry{"kaniko": {SkipParityChecks: true, ActivationWrapper: []string{"/opt/esp/entrypoint.sh"}}})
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
	d.Activation = activation(map[string]activationEntry{"kaniko": {SkipParityChecks: true, ActivationWrapper: []string{"/opt/esp/entrypoint.sh"}}})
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

// TS-04-01/02: cexec reads the EXACT controller key spellings execSocket / skipParityChecks /
// activationWrapper — proven by feeding resolveActivation raw JSON literals (NOT a Go-struct
// marshal, which would hide a key-spelling drift). This is the joined-contract anchor for the
// off-wire IC-02 pair whose producer (controller) lives in a different module, and `execSocket` is
// the load-bearing member: misspell it and every container is unreachable.
func TestActivationKeySpellingAnchor(t *testing.T) {
	rec := &recordedExec{}
	d, _, _ := baseDeps(rec)

	// TS-04-01: the `execSocket` + `skipParityChecks` keys, on a tool whose socket value is the
	// DEV-side client path (the controller mounts that tool's own emptyDir at /kubecoderenvtools/var
	// in the tool and here in the client), which is what the channel carries; the path itself is
	// opaque to cexec.
	d.Activation = func() ([]byte, bool) {
		return []byte(`{"builder":{"execSocket":"/run/kubecoder-exec/builder/exec.sock","skipParityChecks":true}}`), true
	}
	if act, err := resolveActivation(d, "builder"); err != nil ||
		act.Socket != "/run/kubecoder-exec/builder/exec.sock" || !act.SkipParityChecks || act.Wrapper != nil {
		t.Errorf("resolveActivation(builder literal) = (%+v, %v), want {…builder/exec.sock true nil} — exact keys execSocket/skipParityChecks", act, err)
	}

	// TS-04-02: the `activationWrapper` key, on a parity sidecar's socket path — the shared
	// /run/user/<uid> runtime emptyDir both ends mount at the same path, so one string serves both.
	d.Activation = func() ([]byte, bool) {
		return []byte(`{"esp-idf":{"execSocket":"/run/user/1000/cexec-esp-idf.sock","activationWrapper":["/opt/esp/entrypoint.sh"]}}`), true
	}
	if act, err := resolveActivation(d, "esp-idf"); err != nil ||
		act.Socket != "/run/user/1000/cexec-esp-idf.sock" || act.SkipParityChecks ||
		!reflect.DeepEqual(act.Wrapper, []string{"/opt/esp/entrypoint.sh"}) {
		t.Errorf("resolveActivation(esp-idf literal) = (%+v, %v), want {…esp-idf.sock false [/opt/esp/entrypoint.sh]} — exact key activationWrapper", act, err)
	}
}

// --- helpers ---

// bodyOf extracts the `bash -lc` body (the third Command element) from a plan, asserting the
// invariable `bash -lc` form every test relies on.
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
