package server_test

import (
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
)

// envNamePath returns a t.TempDir()-based env-name path (its parent does not yet exist, so Write
// must MkdirAll) and the opts that point the route's Config.EnvNamePath field at it.
func envNameOpts(t *testing.T) (internaltest.SettingsOpts, string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "kubecoder", "env-name")
	return internaltest.SettingsOpts{ControlToken: authToken, HasToken: true, EnvNamePath: path}, path
}

// TS-04-01: POST /env-name {"name":"renamed"} with the control token rewrites the file → 204, and
// the env-name file holds "renamed\n".
func TestEnvNameSetRewrites(t *testing.T) {
	opts, path := envNameOpts(t)
	h := server.New(readyRuntime(opts))

	rec := doBodyToken(t, h, "POST", "/env-name", authToken, `{"name":"renamed"}`)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", rec.Code)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read env-name file: %v", err)
	}
	if string(data) != "renamed\n" {
		t.Errorf("file content = %q, want %q", string(data), "renamed\n")
	}
}

// TS-04-02: POST /env-name {"name":""} (a clear) with the control token removes a pre-existing file
// → 204, and the env-name file is gone.
func TestEnvNameClearRemoves(t *testing.T) {
	opts, path := envNameOpts(t)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	if err := os.WriteFile(path, []byte("stale\n"), 0o644); err != nil {
		t.Fatalf("seed env-name file: %v", err)
	}
	h := server.New(readyRuntime(opts))

	rec := doBodyToken(t, h, "POST", "/env-name", authToken, `{"name":""}`)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", rec.Code)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Errorf("env-name file still present after a clear (stat err = %v)", err)
	}
}

// TS-04-03: POST /env-name without the control token → 401 problem+json, and the env-name file is
// NOT written (the bearer check runs before the body is read).
func TestEnvNameRequiresControlToken(t *testing.T) {
	opts, path := envNameOpts(t)
	h := server.New(readyRuntime(opts))

	// No Authorization header.
	rec := doBodyToken(t, h, "POST", "/env-name", "", `{"name":"x"}`)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("no-token status = %d, want 401", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
		t.Errorf("content-type = %q, want problem+json", ct)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != string(contracts.ProblemTypeUnauthenticated) {
		t.Errorf("problem type = %q, want %q", prob.Type, contracts.ProblemTypeUnauthenticated)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Errorf("env-name file written despite a 401 (stat err = %v)", err)
	}

	// The per-env SELF-ACTION token (the OTHER per-hop bearer — the one the in-pod `kc env
	// rename` CLI presents to surface ①) is also rejected here: this route is gated on the CONTROL
	// token ONLY, so presenting the self-action token must 401 and write nothing. This pins the
	// two-token invariant — the brief's "never crossed" property — explicitly, not just "any wrong
	// token". (authToken is the control token; a distinct value stands in for the self-action token.)
	const selfActionToken = "self-action-token"
	if selfActionToken == authToken {
		t.Fatal("test bug: the self-action stand-in must differ from the control token")
	}
	rec = doBodyToken(t, h, "POST", "/env-name", selfActionToken, `{"name":"x"}`)
	if rec.Code != http.StatusUnauthorized {
		t.Errorf("self-action-token status = %d, want 401 (the route is the control token's, never the self-action token's)", rec.Code)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Errorf("env-name file written despite a self-action-token 401 (stat err = %v)", err)
	}
}

// TS-04-04: POST /env-name with the control token but a path the worker cannot write (a parent that
// is a regular file) → 500 problem+json. The 500 is a worker-internal best-effort code the
// controller swallows (CT-07), not a contract guarantee, but the failure branch is real and asserted.
func TestEnvNameWriteFailureReturns500(t *testing.T) {
	// Build a path whose ancestor is a regular file, so envname.Write's MkdirAll fails (mirrors the
	// envname package's TS-01-05 unwritable-parent trick).
	blocker := filepath.Join(t.TempDir(), "blocker")
	if err := os.WriteFile(blocker, []byte("x"), 0o644); err != nil {
		t.Fatalf("write blocker: %v", err)
	}
	opts := internaltest.SettingsOpts{ControlToken: authToken, HasToken: true, EnvNamePath: filepath.Join(blocker, "env-name")}
	h := server.New(readyRuntime(opts))

	rec := doBodyToken(t, h, "POST", "/env-name", authToken, `{"name":"renamed"}`)
	if rec.Code != http.StatusInternalServerError {
		t.Fatalf("status = %d, want 500", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
		t.Errorf("content-type = %q, want problem+json", ct)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != string(contracts.ProblemTypeInternal) {
		t.Errorf("problem type = %q, want %q", prob.Type, contracts.ProblemTypeInternal)
	}
}
