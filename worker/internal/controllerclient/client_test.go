package controllerclient_test

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

const (
	testEnvID = "pvginkel-designassistant-a3efb1"
	testToken = "pvginkel-designassistant-a3efb1.s3cret"
)

// TS-01-01: Sync POSTs to /environments/{envId}/sync with the self-action-token bearer and the mode
// in the body, and a 200 decodes the full SyncResult, classified as StatusOK.
func TestSyncOKRequestShapingAndDecode(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			t.Errorf("method = %s, want POST", r.Method)
		}
		if r.URL.Path != "/environments/"+testEnvID+"/sync" {
			t.Errorf("path = %q, want /environments/%s/sync", r.URL.Path, testEnvID)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer "+testToken {
			t.Errorf("Authorization = %q, want Bearer <self-action-token>", got)
		}
		if got := r.Header.Get("Content-Type"); got != "application/json" {
			t.Errorf("Content-Type = %q, want application/json", got)
		}
		var req struct {
			Mode string `json:"mode"`
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Errorf("decode body: %v", err)
		}
		if req.Mode != "full-sync" {
			t.Errorf("body mode = %q, want full-sync", req.Mode)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"mode":"full-sync","repos":[{"path":"Lib","outcome":"cloned","reason":null}],"restartNeeded":["ports","services"],"restartPerformed":true}`))
	}))
	defer srv.Close()

	c := controllerclient.New(srv.URL, testToken)
	res := c.Sync(testEnvID, "full-sync")

	if res.Status != controllerclient.StatusOK {
		t.Fatalf("status = %v, want StatusOK", res.Status)
	}
	if res.Result.Mode != "full-sync" {
		t.Errorf("result mode = %q, want full-sync", res.Result.Mode)
	}
	if len(res.Result.Repos) != 1 || res.Result.Repos[0].Path != "Lib" || res.Result.Repos[0].Outcome != "cloned" {
		t.Errorf("repos = %+v, want one cloned Lib", res.Result.Repos)
	}
	if res.Result.Repos[0].Reason != nil {
		t.Errorf("repo reason = %v, want nil", res.Result.Repos[0].Reason)
	}
	if len(res.Result.RestartNeeded) != 2 || res.Result.RestartNeeded[0] != "ports" || res.Result.RestartNeeded[1] != "services" {
		t.Errorf("restartNeeded = %v, want [ports services]", res.Result.RestartNeeded)
	}
	if !res.Result.RestartPerformed {
		t.Error("restartPerformed = false, want true")
	}
}

// TS-01-02: a 409 with a restart-required problem body (restartNeeded set) classifies as
// StatusConflict and exposes the deltas to the caller.
func TestSyncConflictRestartRequiredSurfacesDeltas(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"type":"restart-required","status":409,"title":"restart required","restartNeeded":["ports","services"]}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).Sync(testEnvID, "safe-sync")
	if res.Status != controllerclient.StatusConflict {
		t.Fatalf("status = %v, want StatusConflict", res.Status)
	}
	if len(res.RestartNeeded) != 2 || res.RestartNeeded[0] != "ports" || res.RestartNeeded[1] != "services" {
		t.Errorf("restartNeeded = %v, want [ports services]", res.RestartNeeded)
	}
}

// TS-01-03: a 409 env-not-running conflict (no restartNeeded) classifies as StatusConflict with an
// empty RestartNeeded.
func TestSyncConflictEnvNotRunningHasNoDeltas(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"type":"conflict","status":409,"title":"env not running"}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).Sync(testEnvID, "safe-sync")
	if res.Status != controllerclient.StatusConflict {
		t.Fatalf("status = %v, want StatusConflict", res.Status)
	}
	if len(res.RestartNeeded) != 0 {
		t.Errorf("restartNeeded = %v, want empty for env-not-running", res.RestartNeeded)
	}
}

// TS-01-04: a 403 classifies as StatusForbidden.
func TestSyncForbidden(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusForbidden)
		_, _ = w.Write([]byte(`{"type":"forbidden","status":403,"title":"cross-env"}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).Sync(testEnvID, "safe-sync")
	if res.Status != controllerclient.StatusForbidden {
		t.Fatalf("status = %v, want StatusForbidden", res.Status)
	}
}

// TS-01-05: any other non-2xx (here 500, 401, 422) classifies as StatusOther with the code preserved.
func TestSyncOtherStatusPreservesCode(t *testing.T) {
	for _, code := range []int{http.StatusInternalServerError, http.StatusUnauthorized, http.StatusUnprocessableEntity} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(code)
		}))
		res := controllerclient.New(srv.URL, testToken).Sync(testEnvID, "safe-sync")
		srv.Close()
		if res.Status != controllerclient.StatusOther {
			t.Errorf("status for %d = %v, want StatusOther", code, res.Status)
		}
		if res.HTTPStatus != code {
			t.Errorf("HTTPStatus = %d, want %d (preserved for the message)", res.HTTPStatus, code)
		}
	}
}

// TS-01-05b: a malformed 200 body classifies as StatusOther (exceptional decode failure).
func TestSyncMalformed200IsOther(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`not json`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).Sync(testEnvID, "safe-sync")
	if res.Status != controllerclient.StatusOther {
		t.Fatalf("status = %v, want StatusOther for a malformed 200 body", res.Status)
	}
	if res.HTTPStatus != http.StatusOK {
		t.Errorf("HTTPStatus = %d, want 200 (the only signal for a malformed body)", res.HTTPStatus)
	}
}

// TS-01-06: a base URL pointing at a closed server (no HTTP response) classifies as StatusTransport.
func TestSyncTransportFailure(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	url := srv.URL
	srv.Close() // close before the call so the dial fails — no HTTP response.

	res := controllerclient.New(url, testToken).Sync(testEnvID, "safe-sync")
	if res.Status != controllerclient.StatusTransport {
		t.Fatalf("status = %v, want StatusTransport for an unreachable controller", res.Status)
	}
	if res.Err == nil {
		t.Error("transport failure must carry the underlying error")
	}
}

// --- TS-05: controllerclient.Rename ---

// TS-05-01: Rename POSTs to /environments/{envId}/rename with the self-action-token bearer, the JSON
// content type, and the inline {"name": ...} body.
func TestRenameRequestShaping(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			t.Errorf("method = %s, want POST", r.Method)
		}
		if r.URL.Path != "/environments/"+testEnvID+"/rename" {
			t.Errorf("path = %q, want /environments/%s/rename", r.URL.Path, testEnvID)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer "+testToken {
			t.Errorf("Authorization = %q, want Bearer <self-action-token>", got)
		}
		if got := r.Header.Get("Content-Type"); got != "application/json" {
			t.Errorf("Content-Type = %q, want application/json", got)
		}
		var req struct {
			Name string `json:"name"`
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Errorf("decode body: %v", err)
		}
		if req.Name != "foo" {
			t.Errorf("body name = %q, want foo", req.Name)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"envId":"` + testEnvID + `","name":"foo","status":"running"}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).Rename(testEnvID, "foo")
	if res.Status != controllerclient.RenameStatusOK {
		t.Fatalf("status = %v, want RenameStatusOK", res.Status)
	}
}

// TS-05-02: a 200 with name="foo" classifies as RenameStatusOK with Name pointing at "foo".
func TestRenameOKNamePresent(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"envId":"` + testEnvID + `","name":"foo","status":"running"}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).Rename(testEnvID, "foo")
	if res.Status != controllerclient.RenameStatusOK {
		t.Fatalf("status = %v, want RenameStatusOK", res.Status)
	}
	if res.Name == nil || *res.Name != "foo" {
		t.Errorf("Name = %v, want a pointer to \"foo\"", res.Name)
	}
}

// TS-05-03: a 200 with name=null classifies as RenameStatusOK with Name == nil (the clear target).
func TestRenameOKNameNull(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"envId":"` + testEnvID + `","name":null,"status":"running"}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).Rename(testEnvID, "")
	if res.Status != controllerclient.RenameStatusOK {
		t.Fatalf("status = %v, want RenameStatusOK", res.Status)
	}
	if res.Name != nil {
		t.Errorf("Name = %v, want nil (the cleared target)", *res.Name)
	}
}

// TS-05-04: BOTH 422 (invalid name) and 409 (conflict / deleting) classify as RenameStatusRefused —
// the `case 422, 409:` fold. This differs from synccli, where 422 is NOT folded into a refusal.
func TestRenameRefusedFolds422And409(t *testing.T) {
	for _, code := range []int{http.StatusUnprocessableEntity, http.StatusConflict} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(code)
			_, _ = w.Write([]byte(`{"type":"invalid","title":"refused"}`))
		}))
		res := controllerclient.New(srv.URL, testToken).Rename(testEnvID, "bad")
		srv.Close()
		if res.Status != controllerclient.RenameStatusRefused {
			t.Errorf("status for %d = %v, want RenameStatusRefused (422 and 409 both fold here)", code, res.Status)
		}
	}
}

// TS-05-05: a 403 classifies as RenameStatusForbidden.
func TestRenameForbidden(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusForbidden)
		_, _ = w.Write([]byte(`{"type":"forbidden","status":403,"title":"cross-env"}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).Rename(testEnvID, "foo")
	if res.Status != controllerclient.RenameStatusForbidden {
		t.Fatalf("status = %v, want RenameStatusForbidden", res.Status)
	}
}

// TS-05-06: any other non-2xx (here 500, 401, 404) classifies as RenameStatusOther with the code
// preserved.
func TestRenameOtherStatusPreservesCode(t *testing.T) {
	for _, code := range []int{http.StatusInternalServerError, http.StatusUnauthorized, http.StatusNotFound} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(code)
		}))
		res := controllerclient.New(srv.URL, testToken).Rename(testEnvID, "foo")
		srv.Close()
		if res.Status != controllerclient.RenameStatusOther {
			t.Errorf("status for %d = %v, want RenameStatusOther", code, res.Status)
		}
		if res.HTTPStatus != code {
			t.Errorf("HTTPStatus = %d, want %d (preserved for the message)", res.HTTPStatus, code)
		}
	}
}

// TS-05-07: a base URL pointing at a closed server (no HTTP response) classifies as
// RenameStatusTransport with a non-nil Err.
func TestRenameTransportFailure(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	url := srv.URL
	srv.Close() // close before the call so the dial fails — no HTTP response.

	res := controllerclient.New(url, testToken).Rename(testEnvID, "foo")
	if res.Status != controllerclient.RenameStatusTransport {
		t.Fatalf("status = %v, want RenameStatusTransport for an unreachable controller", res.Status)
	}
	if res.Err == nil {
		t.Error("transport failure must carry the underlying error")
	}
}
