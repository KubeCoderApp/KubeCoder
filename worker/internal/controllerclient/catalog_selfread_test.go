package controllerclient_test

import (
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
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
			"services": [ { "name": "postgres", "description": "Postgres 16 relational database.", "ports": [ { "port": 5432, "type": "tcp/udp" } ],
				"memoryLimit": "1Gi", "mountWork": false } ],
			"toolchains": [ { "name": "esp-idf", "description": "ESP-IDF firmware toolchain.", "ports": [],
				"memoryLimit": "4Gi", "homeOverlays": [".ccache", ".espressif"] } ],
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
	// A service's sidecar memory ceiling (slice 252), the field a toolchain carries too.
	if res.View.Services[0].MemoryLimit != "1Gi" {
		t.Errorf("service memory limit = %q, want 1Gi", res.View.Services[0].MemoryLimit)
	}
	if len(res.View.Toolchains) != 1 || res.View.Toolchains[0].Name != "esp-idf" {
		t.Errorf("toolchains = %+v, want one esp-idf", res.View.Toolchains)
	}
	// The sidecar's memory ceiling and the home paths the entry already supplies (slice 218).
	if res.View.Toolchains[0].MemoryLimit != "4Gi" ||
		!reflect.DeepEqual(res.View.Toolchains[0].HomeOverlays, []string{".ccache", ".espressif"}) {
		t.Errorf("toolchain = %+v, want its memory limit and home overlays decoded", res.View.Toolchains[0])
	}
	if len(res.View.Secrets) != 2 || res.View.Secrets[0] != "github-rw" {
		t.Errorf("secrets = %v, want [github-rw openai-api-key]", res.View.Secrets)
	}
	if len(res.View.Profiles) != 1 || res.View.Profiles[0] != "claude-dev" {
		t.Errorf("profiles = %v, want [claude-dev]", res.View.Profiles)
	}
}

// A service's `mountWork` flag (slice 246) decodes as the controller sends it, true and false alike —
// the controller sends it on every service — and it is a service's field alone.
func TestCatalogDecodesAServicesWorkMount(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"services": [
				{ "name": "sync", "description": "", "ports": [], "mountWork": true },
				{ "name": "postgres", "description": "", "ports": [], "mountWork": false }
			],
			"toolchains": [], "secrets": [], "profiles": []
		}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, "").Catalog()
	if res.Status != controllerclient.CatalogOK {
		t.Fatalf("status = %v, want CatalogOK", res.Status)
	}
	if len(res.View.Services) != 2 || !res.View.Services[0].MountWork || res.View.Services[1].MountWork {
		t.Errorf("services = %+v, want sync mounting /work and postgres not", res.View.Services)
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

// A non-2xx that DID carry a problem document hands the controller's own words to the caller — the
// catalog read's half of #478.
func TestCatalogCarriesTheProblemDocument(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"type":"secret-catalog-unavailable","status":503,"title":"the secret catalog is unavailable","detail":"try again shortly"}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, "").Catalog()
	if res.Problem.Title != "the secret catalog is unavailable" || res.Problem.Detail != "try again shortly" {
		t.Errorf("decoded (%q,%q), want the controller's title and detail", res.Problem.Title, res.Problem.Detail)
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

// A 200 decodes the LIVE env-facts subset `kc env describe` renders — each composed service's
// readiness and last termination, the two lifecycle capabilities (codeTunnel / sshd) and the declared repos — from a
// realistic Environment payload; the name+status `kc status` reads still decode alongside them. The payload's compose-time
// keys ride along undecoded on purpose: `exposedPorts`, `ports`, `endpoints`, `memoryLimit` and the
// `github` / `fleetAdmin` / `samba` capability leaves are read from the pod's own mounted env file,
// and this decode is the tolerant subset that proves they cost nothing here.
func TestSelfReadDecodesFullEnvFacts(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"envId": "` + testEnvID + `",
			"name": "my-env",
			"status": "running",
			"mode": "normal",
			"issues": [],
			"capabilities": {
				"capacityExempt": { "enabled": true },
				"codeTunnel": { "autoStart": false, "state": "active", "url": "https://kubecoder.home/tunnel" },
				"github": { "level": "rw" },
				"fleetAdmin": { "enabled": true },
				"samba": { "enabled": true },
				"sshd": { "enabled": true, "state": "running", "url": "https://kubecoder.home/environments/` + testEnvID + `/ssh/open" }
			},
			"services": [
				{ "name": "postgres", "state": "ready", "exposedPorts": [],
				  "lastTermination": { "reason": "OOMKilled", "exitCode": 137, "finishedAt": "2026-11-12T08:15:30Z" } },
				{ "name": "minio", "state": "ready", "exposedPorts": [ { "port": 9000, "type": "http", "url": "http://` + testEnvID + `.home:9000" } ],
				  "lastTermination": null }
			],
			"ports": [ { "name": "web", "port": 5000, "type": "http", "url": "http://` + testEnvID + `.home:5000" } ],
			"endpoints": { "host": "` + testEnvID + `.home", "dnsName": "` + testEnvID + `.home", "loadBalancerIP": "192.0.2.37" },
			"memoryLimit": "8Gi",
			"repos": [
				{ "url": "https://github.com/pvginkel/DesignAssistant.git", "dir": "/work/DesignAssistant", "shared": false, "ref": "develop" },
				{ "url": "https://github.com/netide/Thing.git", "dir": "/work/libs/thing", "shared": true, "ref": null }
			],
			"repoDirs": [ "DesignAssistant" ],
			"packages": [ "uv" ]
		}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).SelfRead(testEnvID)
	if res.Status != controllerclient.EnvReadOK {
		t.Fatalf("status = %v, want EnvReadOK", res.Status)
	}
	env := res.Env
	// The task 03 use (name + status) still decodes.
	if env.Name == nil || *env.Name != "my-env" || env.Status != "running" {
		t.Errorf("name/status = %v/%q, want my-env/running", env.Name, env.Status)
	}
	if env.Mode != "normal" || len(env.Issues) != 0 {
		t.Errorf("mode/issues = %q/%+v, want normal with no issues", env.Mode, env.Issues)
	}
	// Deep-equal, not field-by-field: it is what witnesses that the payload's three compose-time
	// capability leaves reach NOTHING here — the decode carries no field they could land in.
	wantCaps := controllerclient.Capabilities{
		CapacityExempt: controllerclient.CapacityExemptCapability{Enabled: true},
		CodeTunnel:     controllerclient.TunnelCapability{State: "active", URL: "https://kubecoder.home/tunnel"},
		Sshd: controllerclient.SshdCapability{
			State: "running",
			URL:   "https://kubecoder.home/environments/" + testEnvID + "/ssh/open",
		},
	}
	if env.Capabilities != wantCaps {
		t.Errorf("capabilities decoded wrong: %+v, want %+v", env.Capabilities, wantCaps)
	}
	if len(env.Services) != 2 || env.Services[0].Name != "postgres" || env.Services[0].State != "ready" ||
		env.Services[1].Name != "minio" {
		t.Fatalf("services = %+v, want postgres+minio with their states", env.Services)
	}
	killed := env.Services[0].LastTermination
	if killed == nil || killed.Reason == nil || *killed.Reason != "OOMKilled" ||
		killed.ExitCode == nil || *killed.ExitCode != 137 ||
		killed.FinishedAt == nil || *killed.FinishedAt != "2026-11-12T08:15:30Z" {
		t.Errorf("postgres lastTermination = %+v, want OOMKilled / 137 / 2026-11-12T08:15:30Z", killed)
	}
	if env.Services[1].LastTermination != nil {
		t.Errorf("minio lastTermination = %+v, want nil for the wire's null", env.Services[1].LastTermination)
	}
	develop := "develop"
	wantRepos := []controllerclient.DeclaredRepo{
		{URL: "https://github.com/pvginkel/DesignAssistant.git", Dir: "/work/DesignAssistant", Shared: false, Ref: &develop},
		{URL: "https://github.com/netide/Thing.git", Dir: "/work/libs/thing", Shared: true, Ref: nil},
	}
	if !reflect.DeepEqual(env.Repos, wantRepos) {
		t.Errorf("repos = %+v, want %+v", env.Repos, wantRepos)
	}
}

// A recovery env's 200 decodes the mode (D205) and the issues channel (D165) that carries the
// refusal behind it, alongside the floor pod's empty services/ports. The decode is a subset, so the
// entry's `time` and the payload's other keys are ignored without failing it.
func TestSelfReadDecodesRecoveryModeAndIssues(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"envId": "` + testEnvID + `",
			"name": "my-env",
			"status": "running",
			"mode": "recovery",
			"issues": [
				{ "severity": "error", "title": "The environment is in recovery mode", "detail": "KubeCoder refused this environment's configuration: services.web.port: value is not a valid integer.", "time": "2026-08-10T09:00:00Z" }
			],
			"services": [],
			"ports": [],
			"repos": [ { "url": "https://github.com/pvginkel/DesignAssistant.git", "dir": "/work/DesignAssistant", "shared": false, "ref": null } ],
			"capabilities": { "github": { "level": "none" } }
		}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).SelfRead(testEnvID)
	if res.Status != controllerclient.EnvReadOK {
		t.Fatalf("status = %v, want EnvReadOK", res.Status)
	}
	env := res.Env
	if env.Mode != "recovery" || env.Status != "running" {
		t.Errorf("mode/status = %q/%q, want recovery/running", env.Mode, env.Status)
	}
	if len(env.Issues) != 1 || env.Issues[0].Severity != "error" ||
		env.Issues[0].Title != "The environment is in recovery mode" ||
		!strings.Contains(env.Issues[0].Detail, "services.web.port") {
		t.Fatalf("issues = %+v, want the one recovery-mode error with its refusal", env.Issues)
	}
	if len(env.Repos) != 1 || env.Repos[0].Dir != "/work/DesignAssistant" || env.Repos[0].Ref != nil {
		t.Errorf("repos = %+v, want the primary alone with a null ref", env.Repos)
	}
	// The floor's constant `github: none` grant rides along undecoded, like every other compose-time
	// leaf: `kc env describe` reads the grant off the recovery pod's own env file.
	if env.Capabilities != (controllerclient.Capabilities{}) {
		t.Errorf("capabilities = %+v, want the zero block", env.Capabilities)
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

// A non-2xx that DID carry a problem document hands the controller's own words to the caller — what
// `kc status` and `kc env describe` print in place of a status code (#478).
func TestSelfReadCarriesTheProblemDocument(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusNotFound)
		_, _ = w.Write([]byte(`{"type":"not-found","status":404,"title":"this environment no longer exists","detail":"it was deleted; nothing here will come back"}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).SelfRead(testEnvID)
	if res.Status != controllerclient.EnvReadOther {
		t.Fatalf("status = %v, want EnvReadOther", res.Status)
	}
	if res.Problem.Title != "this environment no longer exists" || res.Problem.Detail != "it was deleted; nothing here will come back" {
		t.Errorf("decoded (%q,%q), want the controller's title and detail", res.Problem.Title, res.Problem.Detail)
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
