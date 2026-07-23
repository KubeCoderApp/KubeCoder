package controllerclient_test

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

// --- Catalog: token-less GET /catalog ---

// The catalog GET hits GET /catalog, sends NO Authorization header (the route is open, D182), and a
// 200 decodes the full catalog — including a populated description (the worker half of the
// end-to-end description mechanism, CT-17).
func TestCatalogTokenlessRequestShapingAndDecode(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("method = %s, want GET", r.Method)
		}
		if r.URL.Path != "/catalog" {
			t.Errorf("path = %q, want /catalog", r.URL.Path)
		}
		if got := r.Header.Get("Authorization"); got != "" {
			t.Errorf("Authorization = %q, want NO header (catalog is token-less)", got)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"services": [ { "name": "postgres", "description": "Postgres 16 relational database.", "ports": [ { "port": 5432, "type": "tcp/udp" } ] } ],
			"toolchains": [ { "name": "esp-idf", "description": "ESP-IDF firmware toolchain.", "ports": [] } ],
			"secrets": [ "github-rw", "openai-api-key" ],
			"profiles": [ "claude-dev" ]
		}`))
	}))
	defer srv.Close()

	// Build the client with a NON-empty token to prove Catalog never presents it regardless.
	res := controllerclient.New(srv.URL, "unused-token").Catalog()
	if res.Status != controllerclient.CatalogOK {
		t.Fatalf("status = %v, want CatalogOK", res.Status)
	}
	if len(res.View.Services) != 1 || res.View.Services[0].Name != "postgres" ||
		res.View.Services[0].Description != "Postgres 16 relational database." {
		t.Errorf("services = %+v, want one postgres with its description", res.View.Services)
	}
	if len(res.View.Services[0].Ports) != 1 || res.View.Services[0].Ports[0].Port != 5432 ||
		res.View.Services[0].Ports[0].Type != "tcp/udp" {
		t.Errorf("service ports = %+v, want [5432 tcp/udp]", res.View.Services[0].Ports)
	}
	if len(res.View.Toolchains) != 1 || res.View.Toolchains[0].Name != "esp-idf" {
		t.Errorf("toolchains = %+v, want one esp-idf", res.View.Toolchains)
	}
	if len(res.View.Secrets) != 2 || res.View.Secrets[0] != "github-rw" {
		t.Errorf("secrets = %v, want [github-rw openai-api-key]", res.View.Secrets)
	}
	if len(res.View.Profiles) != 1 || res.View.Profiles[0] != "claude-dev" {
		t.Errorf("profiles = %v, want [claude-dev]", res.View.Profiles)
	}
}

// An empty catalog decodes to non-nil empty slices (JSON `[]`, not `null`) so the JSON render emits
// `[]` — the `kc project list` idiom.
func TestCatalogEmptyDecodesToEmptySlices(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"services":[],"toolchains":[],"secrets":[],"profiles":[]}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, "").Catalog()
	if res.Status != controllerclient.CatalogOK {
		t.Fatalf("status = %v, want CatalogOK", res.Status)
	}
	if res.View.Services == nil || res.View.Toolchains == nil || res.View.Secrets == nil || res.View.Profiles == nil {
		t.Errorf("empty sections decoded to nil; want non-nil empty slices: %+v", res.View)
	}
}

// A non-2xx classifies as CatalogOther with the code preserved for the message.
func TestCatalogOtherStatusPreservesCode(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, "").Catalog()
	if res.Status != controllerclient.CatalogOther {
		t.Fatalf("status = %v, want CatalogOther", res.Status)
	}
	if res.HTTPStatus != http.StatusInternalServerError {
		t.Errorf("HTTPStatus = %d, want 500", res.HTTPStatus)
	}
}

// A malformed 200 body classifies as CatalogOther (exceptional decode failure) rather than panicking.
func TestCatalogMalformed200IsOther(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`not json`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, "").Catalog()
	if res.Status != controllerclient.CatalogOther {
		t.Fatalf("status = %v, want CatalogOther for a malformed 200 body", res.Status)
	}
	if res.Err == nil {
		t.Error("a malformed body must carry the decode error")
	}
}

// A base URL pointing at a closed server (no HTTP response) folds into CatalogTransport, not a panic.
func TestCatalogTransportFailure(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	url := srv.URL
	srv.Close() // close before the call so the dial fails — no HTTP response.

	res := controllerclient.New(url, "").Catalog()
	if res.Status != controllerclient.CatalogTransport {
		t.Fatalf("status = %v, want CatalogTransport for an unreachable controller", res.Status)
	}
	if res.Err == nil {
		t.Error("transport failure must carry the underlying error")
	}
}

// --- SelfRead: authenticated GET /environments/{envId} ---

// The self-read GET hits GET /environments/{envId}, sends Bearer <self-action-token>, and a 200
// decodes the env's name + status; classified EnvReadOK (reachable AND authenticated).
func TestSelfReadBearerRequestShapingAndDecode(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("method = %s, want GET", r.Method)
		}
		if r.URL.Path != "/environments/"+testEnvID {
			t.Errorf("path = %q, want /environments/%s", r.URL.Path, testEnvID)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer "+testToken {
			t.Errorf("Authorization = %q, want Bearer <self-action-token>", got)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"envId":"` + testEnvID + `","name":"my-env","status":"running"}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).SelfRead(testEnvID)
	if res.Status != controllerclient.EnvReadOK {
		t.Fatalf("status = %v, want EnvReadOK", res.Status)
	}
	if res.Env.Name == nil || *res.Env.Name != "my-env" {
		t.Errorf("name = %v, want a pointer to \"my-env\"", res.Env.Name)
	}
	if res.Env.Status != "running" {
		t.Errorf("status = %q, want running", res.Env.Status)
	}
}

// A null name decodes to Env.Name == nil (callers fall back to env-id).
func TestSelfReadNameNull(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"envId":"` + testEnvID + `","name":null,"status":"stopped"}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).SelfRead(testEnvID)
	if res.Status != controllerclient.EnvReadOK {
		t.Fatalf("status = %v, want EnvReadOK", res.Status)
	}
	if res.Env.Name != nil {
		t.Errorf("name = %v, want nil for a null display name", *res.Env.Name)
	}
}

// BOTH 401 (absent/garbage bearer) and 403 (a token for a different env) classify as
// EnvReadUnauthenticated (reachable but not authenticated) with the code preserved.
func TestSelfReadUnauthenticatedFolds401And403(t *testing.T) {
	for _, code := range []int{http.StatusUnauthorized, http.StatusForbidden} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(code)
		}))
		res := controllerclient.New(srv.URL, testToken).SelfRead(testEnvID)
		srv.Close()
		if res.Status != controllerclient.EnvReadUnauthenticated {
			t.Errorf("status for %d = %v, want EnvReadUnauthenticated", code, res.Status)
		}
		if res.HTTPStatus != code {
			t.Errorf("HTTPStatus = %d, want %d", res.HTTPStatus, code)
		}
	}
}

// Any other non-2xx (404 / 500) classifies as EnvReadOther with the code preserved.
func TestSelfReadOtherStatusPreservesCode(t *testing.T) {
	for _, code := range []int{http.StatusNotFound, http.StatusInternalServerError} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(code)
		}))
		res := controllerclient.New(srv.URL, testToken).SelfRead(testEnvID)
		srv.Close()
		if res.Status != controllerclient.EnvReadOther {
			t.Errorf("status for %d = %v, want EnvReadOther", code, res.Status)
		}
		if res.HTTPStatus != code {
			t.Errorf("HTTPStatus = %d, want %d", res.HTTPStatus, code)
		}
	}
}

// A closed server (no HTTP response) folds into EnvReadTransport with a non-nil Err.
func TestSelfReadTransportFailure(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	url := srv.URL
	srv.Close() // close before the call so the dial fails — no HTTP response.

	res := controllerclient.New(url, testToken).SelfRead(testEnvID)
	if res.Status != controllerclient.EnvReadTransport {
		t.Fatalf("status = %v, want EnvReadTransport for an unreachable controller", res.Status)
	}
	if res.Err == nil {
		t.Error("transport failure must carry the underlying error")
	}
}
