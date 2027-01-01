package controllerclient_test

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

func steps(pairs ...string) *controllerclient.SetupStatus {
	s := &controllerclient.SetupStatus{}
	for i := 0; i < len(pairs); i += 2 {
		s.Steps = append(s.Steps, controllerclient.SetupStep{Name: pairs[i], Status: pairs[i+1]})
	}
	return s
}

// The setup state and the status text for every shape the self-read takes. SetupRunning alone says
// whether setup runs: a step that already failed leaves it running, and a blob with no running step
// (the gap between two steps) leaves it running too. A nil Setup with SetupRunning false is "not
// reported yet", which reads as neither done nor plain `running`.
func TestSetupStateAndStatusText(t *testing.T) {
	cases := []struct {
		name      string
		env       controllerclient.Environment
		wantState controllerclient.SetupState
		wantText  string
	}{
		{
			name: "a step is running",
			env: controllerclient.Environment{Status: "running", SetupRunning: true,
				Setup: steps("apt-install", "succeeded", "project-setup-KubeCoder", "running")},
			wantState: controllerclient.SetupStateRunning,
			wantText:  "running, setting up: project-setup-KubeCoder",
		},
		{
			name: "the gap between one step's outcome and the next step's start",
			env: controllerclient.Environment{Status: "running", SetupRunning: true,
				Setup: steps("apt-install", "succeeded")},
			wantState: controllerclient.SetupStateRunning,
			wantText:  "running, setting up",
		},
		{
			name: "a step failed and a later one is running",
			env: controllerclient.Environment{Status: "running", SetupRunning: true,
				Setup: steps("apt-install", "failed", "setup-1", "running")},
			wantState: controllerclient.SetupStateRunning,
			wantText:  "running, setting up: setup-1",
		},
		{
			name: "a step failed and the sequence is between steps",
			env: controllerclient.Environment{Status: "running", SetupRunning: true,
				Setup: steps("apt-install", "failed")},
			wantState: controllerclient.SetupStateRunning,
			wantText:  "running, setting up",
		},
		{
			name:      "running before the worker reported a step",
			env:       controllerclient.Environment{Status: "running", SetupRunning: true},
			wantState: controllerclient.SetupStateRunning,
			wantText:  "running, setting up",
		},
		{
			name: "ended, every step succeeded or was skipped",
			env: controllerclient.Environment{Status: "running",
				Setup: steps("apt-install", "skipped", "setup-1", "succeeded")},
			wantState: controllerclient.SetupStateDone,
			wantText:  "running",
		},
		{
			name:      "ended with no step to run",
			env:       controllerclient.Environment{Status: "running", Setup: steps()},
			wantState: controllerclient.SetupStateDone,
			wantText:  "running",
		},
		{
			name: "ended, a step failed",
			env: controllerclient.Environment{Status: "running",
				Setup: steps("apt-install", "failed", "setup-1", "succeeded")},
			wantState: controllerclient.SetupStateFailed,
			wantText:  "running, setup failed",
		},
		{
			name:      "not reported yet",
			env:       controllerclient.Environment{Status: "running"},
			wantState: controllerclient.SetupStateNotReported,
			wantText:  "running, setup not reported yet",
		},
		{
			name: "a status other than running prints alone",
			env: controllerclient.Environment{Status: "stopping", SetupRunning: true,
				Setup: steps("setup-1", "running")},
			wantState: controllerclient.SetupStateRunning,
			wantText:  "stopping",
		},
		{
			name:      "a starting env the worker has not reported for",
			env:       controllerclient.Environment{Status: "starting"},
			wantState: controllerclient.SetupStateNotReported,
			wantText:  "starting",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := tc.env.SetupState(); got != tc.wantState {
				t.Errorf("SetupState() = %q, want %q", got, tc.wantState)
			}
			if got := tc.env.StatusText(); got != tc.wantText {
				t.Errorf("StatusText() = %q, want %q", got, tc.wantText)
			}
		})
	}
}

// The four states are the `setup` values of `kc env describe --output=json`.
func TestSetupStateValues(t *testing.T) {
	for state, want := range map[controllerclient.SetupState]string{
		controllerclient.SetupStateRunning:     "running",
		controllerclient.SetupStateDone:        "done",
		controllerclient.SetupStateFailed:      "failed",
		controllerclient.SetupStateNotReported: "not-reported",
	} {
		if string(state) != want {
			t.Errorf("state = %q, want %q", state, want)
		}
	}
}

func selfReadOf(t *testing.T, body string) controllerclient.Environment {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(body))
	}))
	defer srv.Close()
	res := controllerclient.New(srv.URL, testToken).SelfRead(testEnvID)
	if res.Status != controllerclient.EnvReadOK {
		t.Fatalf("status = %v, want EnvReadOK (err %v)", res.Status, res.Err)
	}
	return res.Env
}

// The self-read's `setup` blob and `setupRunning` decode as the wire carries them. The blob's
// `overall` already reads `failed` here while `setup-1` still runs: the decode drops it, and the
// state comes out running.
func TestSelfReadDecodesTheSetupStateWhileALaterStepRuns(t *testing.T) {
	env := selfReadOf(t, `{
		"envId": "`+testEnvID+`", "name": "my-env", "status": "running", "mode": "normal",
		"setup": {
			"overall": "failed",
			"steps": [
				{ "name": "apt-install", "command": "apt-get install -y openjdk-8-jdk", "status": "failed", "outputTail": "E: Unable to locate package" },
				{ "name": "setup-1", "command": "uv sync", "status": "running", "outputTail": "" }
			]
		},
		"setupRunning": true,
		"issues": [], "services": [], "repos": []
	}`)
	if !env.SetupRunning || env.Setup == nil || len(env.Setup.Steps) != 2 ||
		env.Setup.Steps[0] != (controllerclient.SetupStep{Name: "apt-install", Status: "failed"}) ||
		env.Setup.Steps[1] != (controllerclient.SetupStep{Name: "setup-1", Status: "running"}) {
		t.Fatalf("setup decoded wrong: running=%v setup=%+v", env.SetupRunning, env.Setup)
	}
	if got := env.SetupState(); got != controllerclient.SetupStateRunning {
		t.Errorf("SetupState() = %q, want running while setupRunning is true", got)
	}
	if got := env.StatusText(); got != "running, setting up: setup-1" {
		t.Errorf("StatusText() = %q, want running, setting up: setup-1", got)
	}
}

// An env the controller holds no worker status for answers `setup: null` with `setupRunning: false`.
// That decodes to "not reported yet", never to an ended setup.
func TestSelfReadWithNoSetupReportIsNotReportedYet(t *testing.T) {
	env := selfReadOf(t, `{
		"envId": "`+testEnvID+`", "name": "my-env", "status": "running", "mode": "normal",
		"setup": null, "setupRunning": false,
		"issues": [], "services": [], "repos": []
	}`)
	if env.Setup != nil || env.SetupRunning {
		t.Fatalf("setup decoded wrong: running=%v setup=%+v", env.SetupRunning, env.Setup)
	}
	if got := env.SetupState(); got != controllerclient.SetupStateNotReported {
		t.Errorf("SetupState() = %q, want not-reported", got)
	}
}

// Once the worker reports the sequence final, a succeeded blob reads done and the status prints alone.
func TestSelfReadWithAFinishedSetupIsDone(t *testing.T) {
	env := selfReadOf(t, `{
		"envId": "`+testEnvID+`", "name": "my-env", "status": "running", "mode": "normal",
		"setup": { "overall": "succeeded", "steps": [
			{ "name": "setup-1", "command": "uv sync", "status": "succeeded", "outputTail": "Resolved 42 packages" }
		] },
		"setupRunning": false,
		"issues": [], "services": [], "repos": []
	}`)
	if got := env.SetupState(); got != controllerclient.SetupStateDone {
		t.Errorf("SetupState() = %q, want done", got)
	}
	if got := env.StatusText(); got != "running" {
		t.Errorf("StatusText() = %q, want running", got)
	}
}
