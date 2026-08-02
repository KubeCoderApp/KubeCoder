package synccli

import (
	"bytes"
	"errors"
	"strings"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

// fakeClient is a scripted controllerclient.Client: it returns a canned SyncResponse and records the
// env-id + mode each Sync received (and whether it was called at all — the precondition tests assert
// it is NOT dialed).
type fakeClient struct {
	resp     controllerclient.SyncResponse
	calls    int
	gotEnvId string
	gotMode  string
}

func (f *fakeClient) Sync(envId, mode string) controllerclient.SyncResponse {
	f.calls++
	f.gotEnvId = envId
	f.gotMode = mode
	return f.resp
}

// Rename satisfies the controllerclient.Client interface (synccli never calls it). A real call here
// would be a bug, so it panics rather than returning a misleading zero value.
func (f *fakeClient) Rename(string, string) controllerclient.RenameResponse {
	panic("synccli fakeClient.Rename should never be called")
}

func newDeps(c controllerclient.Client) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	return Deps{EnvId: "env-abc", Client: c, Out: &out, Err: &errb}, &out, &errb
}

// TS-02-01: an OK result returns 0 with a human-readable summary on Out (mode, cloned repo, the
// controller's restart reason, restartPerformed); nothing on Err.
func TestSyncOKSummary(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.SyncResponse{
		Status: controllerclient.StatusOK,
		Result: controllerclient.SyncResult{
			Mode:             "full-sync",
			Repos:            []controllerclient.RepoSyncResult{{Path: "Lib", Outcome: "cloned"}},
			RestartReason:    "the exposed ports and the secret mappings changed",
			RestartPerformed: true,
		},
	}}
	d, out, errb := newDeps(fc)

	if code := Sync(d, "full-sync"); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if fc.calls != 1 || fc.gotEnvId != "env-abc" || fc.gotMode != "full-sync" {
		t.Errorf("client called %d times with (%q,%q), want 1 with (env-abc,full-sync)", fc.calls, fc.gotEnvId, fc.gotMode)
	}
	s := out.String()
	// The reason line is asserted WHOLE: the CLI prints the controller's sentence verbatim, and a
	// substring check would pass a worker-side rewording of the closed vocabulary.
	for _, want := range []string{"full-sync", "Lib", "  restart needed: the exposed ports and the secret mappings changed\n", "restart performed: true"} {
		if !strings.Contains(s, want) {
			t.Errorf("summary missing %q; got:\n%s", want, s)
		}
	}
	if errb.Len() != 0 {
		t.Errorf("Err should be empty on success; got: %s", errb.String())
	}
}

// TS-02-02: an OK no-delta safe-sync returns 0 with a concise no-change summary on Out.
func TestSyncOKNoDelta(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.SyncResponse{
		Status: controllerclient.StatusOK,
		Result: controllerclient.SyncResult{Mode: "safe-sync", RestartPerformed: false},
	}}
	d, out, errb := newDeps(fc)

	if code := Sync(d, "safe-sync"); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	s := out.String()
	for _, want := range []string{"safe-sync", "none cloned", "restart needed: none", "restart performed: false"} {
		if !strings.Contains(s, want) {
			t.Errorf("no-change summary missing %q; got:\n%s", want, s)
		}
	}
	if errb.Len() != 0 {
		t.Errorf("Err should be empty on success; got: %s", errb.String())
	}
}

// TS-02-03: a Conflict carrying a restart reason is the restart-required refusal — exit 3, the
// controller's sentence spliced into the message plus the re-run hint on Err (nothing on Out).
func TestSyncConflictRestartRequired(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.SyncResponse{
		Status:        controllerclient.StatusConflict,
		RestartReason: "the exposed ports and the secret mappings changed",
	}}
	d, out, errb := newDeps(fc)

	if code := Sync(d, "safe-sync"); code != 3 {
		t.Fatalf("exit = %d, want 3", code)
	}
	s := errb.String()
	for _, want := range []string{
		"sync refused: a restart is required because the exposed ports and the secret mappings changed\n",
		"--mode " + ModePartial, "--mode " + ModeFull,
	} {
		if !strings.Contains(s, want) {
			t.Errorf("restart-required message missing %q; got:\n%s", want, s)
		}
	}
	if out.Len() != 0 {
		t.Errorf("Out should be empty on a refusal; got: %s", out.String())
	}
}

// TS-02-04: a Conflict carrying NO restart reason is the env-not-running refusal — exit 3 with a
// clear one-line message on Err. The two 409 flavours differ here only by the reason's presence.
func TestSyncConflictEnvNotRunning(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.SyncResponse{Status: controllerclient.StatusConflict}}
	d, out, errb := newDeps(fc)

	if code := Sync(d, "safe-sync"); code != 3 {
		t.Fatalf("exit = %d, want 3", code)
	}
	if !strings.Contains(errb.String(), "not running") {
		t.Errorf("env-not-running message missing; got:\n%s", errb.String())
	}
	if strings.Contains(errb.String(), "restart is required") {
		t.Errorf("env-not-running must NOT be reported as restart-required; got:\n%s", errb.String())
	}
	// No spurious re-run hint when there is no restart reason.
	if strings.Contains(errb.String(), "--mode") {
		t.Errorf("env-not-running must NOT print a re-run hint; got:\n%s", errb.String())
	}
	if out.Len() != 0 {
		t.Errorf("Out should be empty on a refusal; got: %s", out.String())
	}
}

// TS-02-05: a Forbidden result returns 4 with a clear one-line stderr message.
func TestSyncForbidden(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.SyncResponse{Status: controllerclient.StatusForbidden}}
	d, _, errb := newDeps(fc)

	if code := Sync(d, "safe-sync"); code != 4 {
		t.Fatalf("exit = %d, want 4", code)
	}
	if strings.TrimSpace(errb.String()) == "" {
		t.Error("forbidden must print a clear stderr message")
	}
}

// TS-02-06: a Transport result returns 5 with a controller-unreachable stderr message.
func TestSyncTransport(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.SyncResponse{
		Status: controllerclient.StatusTransport,
		Err:    errors.New("dial tcp: connection refused"),
	}}
	d, _, errb := newDeps(fc)

	if code := Sync(d, "safe-sync"); code != 5 {
		t.Fatalf("exit = %d, want 5", code)
	}
	s := errb.String()
	if !strings.Contains(s, "unreachable") || !strings.Contains(s, "connection refused") {
		t.Errorf("transport message missing the cause; got:\n%s", s)
	}
}

// TS-02-07: an OtherStatus result returns 1 with a stderr message naming the unexpected status.
func TestSyncOtherStatus(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.SyncResponse{
		Status:     controllerclient.StatusOther,
		HTTPStatus: 500,
	}}
	d, _, errb := newDeps(fc)

	if code := Sync(d, "safe-sync"); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "500") {
		t.Errorf("other-status message must name the status; got:\n%s", errb.String())
	}
}

// TS-02-08: a Deps{LoadErr} for the empty-precondition case returns 1, prints the message to Err,
// and NEVER dials the client (Client stays nil / is not invoked).
func TestSyncPreconditionMissingEnvVar(t *testing.T) {
	var errb bytes.Buffer
	d := Deps{LoadErr: "env sync is not configured for this pod: KUBECODER_ENV_TOKEN unset (broken or outdated pod)", Err: &errb}

	if code := Sync(d, "safe-sync"); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "KUBECODER_ENV_TOKEN") {
		t.Errorf("precondition message missing the missing var; got:\n%s", errb.String())
	}
	// Client is nil; reaching it would panic — that it does not proves the client was never dialed.
}

// TS-02-09: a Deps{LoadErr} for the config.Load-failure case returns 1, prints the wrapped error to
// Err, and never dials the client.
func TestSyncPreconditionConfigLoadFailed(t *testing.T) {
	var errb bytes.Buffer
	d := Deps{LoadErr: "cannot load env config: decode env.json: boom", Err: &errb}

	if code := Sync(d, "safe-sync"); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "cannot load env config") {
		t.Errorf("config-load message missing; got:\n%s", errb.String())
	}
}
