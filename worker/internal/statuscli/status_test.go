package statuscli

import (
	"bytes"
	"errors"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// fakeEnvReadClient is a scripted controllerclient.EnvReadClient: it returns a canned EnvResponse and
// records the env-id it received and whether it was called at all (the "both checks run" and
// precondition tests assert on that).
type fakeEnvReadClient struct {
	resp     controllerclient.EnvResponse
	calls    int
	gotEnvId string
}

func (f *fakeEnvReadClient) SelfRead(envId string) controllerclient.EnvResponse {
	f.calls++
	f.gotEnvId = envId
	return f.resp
}

func strptr(s string) *string { return &s }

// modeValue returns the value on the report's `mode:` line. Grepping the whole report for the mode
// word cannot pin it: a recovery env's issue title and detail carry "recovery" too, so a report
// naming the wrong mode would satisfy the grep.
func modeValue(t *testing.T, report string) string {
	t.Helper()
	for _, line := range strings.Split(report, "\n") {
		if rest, ok := strings.CutPrefix(line, "mode:"); ok {
			return strings.TrimSpace(rest)
		}
	}
	t.Fatalf("report has no mode: line; got:\n%s", report)
	return ""
}

// probeOK / probeFail are the two WorkerProbe seams the tests inject.
func probeOK() error   { return nil }
func probeFail() error { return errors.New("dial tcp 127.0.0.1:44555: connect: connection refused") }

func newDeps(probe func() error, c controllerclient.EnvReadClient) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	return Deps{EnvId: "env-abc", WorkerProbe: probe, Client: c, Out: &out, Err: &errb}, &out, &errb
}

// Both checks pass: exit 0, both `ok` lines, the env name + phase from the self-read, and the mode.
// A healthy env has no issues, and then the report grows no issues block at all.
func TestBothPass(t *testing.T) {
	fc := &fakeEnvReadClient{resp: controllerclient.EnvResponse{
		Status: controllerclient.EnvReadOK,
		Env:    controllerclient.Environment{Name: strptr("my-env"), Status: "running", Mode: "normal"},
	}}
	d, out, _ := newDeps(probeOK, fc)

	if code := Run(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if fc.calls != 1 || fc.gotEnvId != "env-abc" {
		t.Errorf("self-read called %d times with %q; want 1 with env-abc", fc.calls, fc.gotEnvId)
	}
	s := out.String()
	for _, want := range []string{"worker daemon:", "ok", "controller:", "my-env", "running"} {
		if !strings.Contains(s, want) {
			t.Errorf("report missing %q; got:\n%s", want, s)
		}
	}
	if got := modeValue(t, s); got != "normal" {
		t.Errorf("mode line = %q, want normal; got:\n%s", got, s)
	}
	if strings.Contains(s, "issues:") {
		t.Errorf("an env with no issues must print no issues block; got:\n%s", s)
	}
}

// A recovery env (D205) says so on its own line, and the refusal that put it there reaches the pod
// through the issues channel (D165). `kc status` is a health check of the two connections: both
// passed here, so the exit code is still 0 — the mode is a fact the report carries, not a third
// check.
func TestRecoveryModeAndItsRefusalPrint(t *testing.T) {
	const refusal = "services.web.port: value is not a valid integer"
	fc := &fakeEnvReadClient{resp: controllerclient.EnvResponse{
		Status: controllerclient.EnvReadOK,
		Env: controllerclient.Environment{
			Name:   strptr("my-env"),
			Status: "running",
			Mode:   "recovery",
			Issues: []controllerclient.Issue{{
				Severity: "error",
				Title:    "The environment is in recovery mode",
				Detail:   "KubeCoder refused this environment's configuration: " + refusal + ". Fix .kubecoder/config.yaml, then restart the environment.",
			}},
		},
	}}
	d, out, _ := newDeps(probeOK, fc)

	if code := Run(d); code != 0 {
		t.Fatalf("exit = %d, want 0 (both health checks passed)", code)
	}
	s := out.String()
	if got := modeValue(t, s); got != "recovery" {
		t.Errorf("mode line = %q, want recovery; got:\n%s", got, s)
	}
	for _, want := range []string{
		"issues:", "[error]", "The environment is in recovery mode",
		refusal, ".kubecoder/config.yaml",
	} {
		if !strings.Contains(s, want) {
			t.Errorf("report missing %q; got:\n%s", want, s)
		}
	}
}

// The issues channel is rendered generically: a warning on a normal env prints exactly like the
// recovery entry does, so nothing in the report branches on issue identity or prose (D165).
func TestIssuesRenderGenericallyOnANormalEnv(t *testing.T) {
	fc := &fakeEnvReadClient{resp: controllerclient.EnvResponse{
		Status: controllerclient.EnvReadOK,
		Env: controllerclient.Environment{
			Name:   strptr("my-env"),
			Status: "running",
			Mode:   "normal",
			Issues: []controllerclient.Issue{
				{Severity: "warning", Title: "Dead weight on disk", Detail: "One shared clone is left over."},
				{Severity: "warning", Title: "A title-only entry"},
			},
		},
	}}
	d, out, _ := newDeps(probeOK, fc)

	if code := Run(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	s := out.String()
	if got := modeValue(t, s); got != "normal" {
		t.Errorf("mode line = %q, want normal; got:\n%s", got, s)
	}
	for _, want := range []string{"[warning] Dead weight on disk", "One shared clone is left over.", "[warning] A title-only entry"} {
		if !strings.Contains(s, want) {
			t.Errorf("report missing %q; got:\n%s", want, s)
		}
	}
	if strings.Contains(s, "recovery") {
		t.Errorf("a normal env must never read as recovery; got:\n%s", s)
	}
}

// The worker is down but the controller check STILL runs and prints (a failing first check never
// suppresses the second); exit 1.
func TestWorkerDownControllerUpStillRunsBoth(t *testing.T) {
	fc := &fakeEnvReadClient{resp: controllerclient.EnvResponse{
		Status: controllerclient.EnvReadOK,
		Env:    controllerclient.Environment{Name: strptr("my-env"), Status: "running", Mode: "normal"},
	}}
	d, out, _ := newDeps(probeFail, fc)

	if code := Run(d); code != 1 {
		t.Fatalf("exit = %d, want 1 (worker down)", code)
	}
	if fc.calls != 1 {
		t.Errorf("the controller check must still run when the worker is down; calls = %d, want 1", fc.calls)
	}
	s := out.String()
	if !strings.Contains(s, "worker daemon:") || !strings.Contains(s, "FAILED") {
		t.Errorf("worker line must report FAILED; got:\n%s", s)
	}
	if !strings.Contains(s, "controller:") || !strings.Contains(s, "ok") {
		t.Errorf("controller line must still print (ok); got:\n%s", s)
	}
}

// The controller is unreachable (transport): exit 1, the worker line still prints, and the message
// says "unreachable".
func TestControllerUnreachable(t *testing.T) {
	fc := &fakeEnvReadClient{resp: controllerclient.EnvResponse{
		Status: controllerclient.EnvReadTransport, Err: errors.New("dial tcp: connection refused"),
	}}
	d, out, _ := newDeps(probeOK, fc)

	if code := Run(d); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	s := out.String()
	if !strings.Contains(s, "controller:") || !strings.Contains(s, "unreachable") {
		t.Errorf("controller line must report unreachable; got:\n%s", s)
	}
}

// The controller is reachable but the token is not accepted (401/403): exit 1, and the message says
// "not authenticated" — DISTINCT from the unreachable wording.
func TestControllerUnauthenticatedDistinctFromUnreachable(t *testing.T) {
	fc := &fakeEnvReadClient{resp: controllerclient.EnvResponse{
		Status: controllerclient.EnvReadUnauthenticated, HTTPStatus: 401,
	}}
	d, out, _ := newDeps(probeOK, fc)

	if code := Run(d); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	s := out.String()
	if !strings.Contains(s, "not authenticated") {
		t.Errorf("controller line must distinguish reachable-but-not-authenticated; got:\n%s", s)
	}
	if strings.Contains(s, "unreachable") {
		t.Errorf("an authenticated-but-refused controller must NOT read as unreachable; got:\n%s", s)
	}
}

// A 503 that carried no problem document puts the controller row on the SAME wording a dial failure
// gets — unreachable — while the exit code stays the scriptable 0-iff-healthy 1.
func TestControllerUnavailableReadsAsUnreachable(t *testing.T) {
	fc := &fakeEnvReadClient{resp: controllerclient.EnvResponse{
		Status: controllerclient.EnvReadUnavailable, HTTPStatus: 503,
	}}
	d, out, _ := newDeps(probeOK, fc)

	if code := Run(d); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	want := "controller:     FAILED (unreachable: " + cliproblem.Unavailable + ")\n"
	if !strings.Contains(out.String(), want) {
		t.Errorf("report missing:\n%s\ngot:\n%s", want, out.String())
	}
}

// Any other non-2xx (404/500) puts the controller's own title on the controller row and its detail
// indented beneath it — the same shape the issues block uses — instead of a status code (#478). An
// answer that carried no problem document falls back to that code, which is then all there is; a
// 200 whose body would not decode falls back to the decode error instead, never to the 200.
func TestControllerOtherStatusQuotesTheController(t *testing.T) {
	cases := []struct {
		name string
		resp controllerclient.EnvResponse
		want string
	}{
		{"problem document", controllerclient.EnvResponse{
			Status: controllerclient.EnvReadOther,
			Problem: controllerclient.Problem{
				Document: true,
				Type:     "not-found",
				Title:    "this environment no longer exists",
				Detail:   "it was deleted; nothing here will come back",
			},
			HTTPStatus: 404,
		}, "controller:     FAILED (this environment no longer exists)\n    it was deleted; nothing here will come back\n"},
		{"no problem document", controllerclient.EnvResponse{
			Status: controllerclient.EnvReadOther, HTTPStatus: 500,
		}, "controller:     FAILED (the controller answered 500)\n"},
		{"malformed 200", controllerclient.EnvResponse{
			Status: controllerclient.EnvReadOther, HTTPStatus: 200,
			Err: errors.New("decode environment: unexpected EOF"),
		}, "controller:     FAILED (the controller's answer could not be read: decode environment: unexpected EOF)\n"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fc := &fakeEnvReadClient{resp: tc.resp}
			d, out, _ := newDeps(probeOK, fc)

			if code := Run(d); code != 1 {
				t.Fatalf("exit = %d, want 1", code)
			}
			if !strings.Contains(out.String(), tc.want) {
				t.Errorf("report missing:\n%s\ngot:\n%s", tc.want, out.String())
			}
		})
	}
}

// A null display name falls back to the env-id on the environment line.
func TestEnvNameFallsBackToEnvId(t *testing.T) {
	fc := &fakeEnvReadClient{resp: controllerclient.EnvResponse{
		Status: controllerclient.EnvReadOK,
		Env:    controllerclient.Environment{Name: nil, Status: "stopped", Mode: "normal"},
	}}
	d, out, _ := newDeps(probeOK, fc)

	if code := Run(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "env-abc") {
		t.Errorf("a null name must fall back to the env-id; got:\n%s", out.String())
	}
}

// A precondition failure (Deps{LoadErr}) returns 1, prints to Err, and runs NEITHER check.
func TestPreconditionLoadErrRunsNothing(t *testing.T) {
	fc := &fakeEnvReadClient{}
	probed := false
	var errb bytes.Buffer
	d := Deps{
		LoadErr:     "kc status is not configured for this pod: KUBECODER_ENV_TOKEN unset (broken or outdated pod)",
		WorkerProbe: func() error { probed = true; return nil },
		Client:      fc,
		Err:         &errb,
	}

	if code := Run(d); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "KUBECODER_ENV_TOKEN") {
		t.Errorf("precondition message missing the missing var; got:\n%s", errb.String())
	}
	if probed || fc.calls != 0 {
		t.Errorf("a precondition failure must run neither check; probed=%v selfReadCalls=%d", probed, fc.calls)
	}
}

// preconditionError requires all THREE preconditions and names each missing piece (never the secret
// value).
func TestPreconditionNamesEachMissingPiece(t *testing.T) {
	if msg := preconditionError(&config.Config{
		Env:             contracts.WorkerEnvConfig{EnvId: "env-abc"},
		ControllerURL:   "http://controller",
		SelfActionToken: "tok",
	}); msg != "" {
		t.Errorf("all preconditions present must yield no LoadErr; got %q", msg)
	}

	msg := preconditionError(&config.Config{}) // all three empty
	for _, want := range []string{"env-id", "KUBECODER_CONTROLLER_URL", "KUBECODER_ENV_TOKEN"} {
		if !strings.Contains(msg, want) {
			t.Errorf("precondition message must name %q; got %q", want, msg)
		}
	}
	// The secret token value itself is never printed — only the variable name.
	if strings.Contains(msg, "tok") {
		t.Errorf("the message must never print the token value; got %q", msg)
	}
}

// environmentLine returns the report's `environment:` line, without its label.
func environmentLine(t *testing.T, report string) string {
	t.Helper()
	for _, line := range strings.Split(report, "\n") {
		if rest, ok := strings.CutPrefix(line, "environment:"); ok {
			return strings.TrimSpace(rest)
		}
	}
	t.Fatalf("report has no environment line; got:\n%s", report)
	return ""
}

// The environment line carries the setup state beside a running status (KC-190): "setting up" with
// the running step for as long as the self-read's setupRunning is true, a step that already failed
// included; plain `(running)` only once setup has ended with no failure; and an env the worker has
// not reported for never reads as plain `(running)`. A status other than `running` prints as it did.
func TestEnvironmentLineCarriesTheSetupState(t *testing.T) {
	step := func(name, status string) controllerclient.SetupStep {
		return controllerclient.SetupStep{Name: name, Status: status}
	}
	blob := func(steps ...controllerclient.SetupStep) *controllerclient.SetupStatus {
		return &controllerclient.SetupStatus{Steps: steps}
	}
	cases := []struct {
		name string
		env  controllerclient.Environment
		want string
	}{
		{
			name: "a step is running",
			env: controllerclient.Environment{Status: "running", SetupRunning: true,
				Setup: blob(step("project-setup-KubeCoder", "running"))},
			want: "KubeCoder (running, setting up: project-setup-KubeCoder)",
		},
		{
			name: "between two steps",
			env: controllerclient.Environment{Status: "running", SetupRunning: true,
				Setup: blob(step("apt-install", "succeeded"))},
			want: "KubeCoder (running, setting up)",
		},
		{
			name: "a failed step while later steps still run",
			env: controllerclient.Environment{Status: "running", SetupRunning: true,
				Setup: blob(step("apt-install", "failed"), step("setup-1", "running"))},
			want: "KubeCoder (running, setting up: setup-1)",
		},
		{
			name: "ended",
			env: controllerclient.Environment{Status: "running",
				Setup: blob(step("project-setup-KubeCoder", "succeeded"))},
			want: "KubeCoder (running)",
		},
		{
			name: "ended with a failed step",
			env: controllerclient.Environment{Status: "running",
				Setup: blob(step("apt-install", "failed"), step("setup-1", "succeeded"))},
			want: "KubeCoder (running, setup failed)",
		},
		{
			name: "not reported yet",
			env:  controllerclient.Environment{Status: "running"},
			want: "KubeCoder (running, setup not reported yet)",
		},
		{
			name: "a status other than running",
			env: controllerclient.Environment{Status: "stopping", SetupRunning: true,
				Setup: blob(step("setup-1", "running"))},
			want: "KubeCoder (stopping)",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			tc.env.Name = strptr("KubeCoder")
			tc.env.Mode = "normal"
			fc := &fakeEnvReadClient{resp: controllerclient.EnvResponse{Status: controllerclient.EnvReadOK, Env: tc.env}}
			d, out, _ := newDeps(probeOK, fc)
			if code := Run(d); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if got := environmentLine(t, out.String()); got != tc.want {
				t.Errorf("environment line = %q, want %q", got, tc.want)
			}
		})
	}
}
