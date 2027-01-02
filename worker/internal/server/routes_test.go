package server_test

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
)

// routeSpec is one entry of the shared surface-③ route-inventory fixture
// (contracts_fixtures/surface3_routes.json): the method, path (with a {name} template segment for
// the /sessions/{name} routes), the declared SUCCESS status, and — for a route whose success
// depends on one (the host-identity PUT, which 500s on a body it cannot use) — the request body to
// drive it with. The controller half of CN-07 reads only (method, path), so the body is Go-side.
type routeSpec struct {
	Method string          `json:"method"`
	Path   string          `json:"path"`
	Status int             `json:"status"`
	Body   json.RawMessage `json:"body"`
}

// loadRoutes reads the shared route-inventory fixture (the single source both this worker probe and
// the controller worker-client test read; consumed read-only). Path is relative to the server pkg
// dir: internal/server -> repo root's contracts_fixtures/.
func loadRoutes(t *testing.T) []routeSpec {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts_fixtures", "surface3_routes.json"))
	if err != nil {
		t.Fatalf("read route fixture: %v", err)
	}
	var routes []routeSpec
	if err := json.Unmarshal(raw, &routes); err != nil {
		t.Fatalf("decode route fixture: %v", err)
	}
	if len(routes) == 0 {
		t.Fatalf("route fixture is empty")
	}
	return routes
}

// routeInventoryRuntime builds the single ready runtime every route in the fixture is drivable to
// its declared success status from: tunnel enabled, a valid token, a FakeSessions with an OpResult
// so POST /sessions succeeds, and a hermetic EnvNamePath under t.TempDir() so the no-body
// POST /env-name Remove path never touches a real system path. It returns server.New's mux itself,
// so the probe can ask which registered pattern serves each row.
func routeInventoryRuntime(t *testing.T) *http.ServeMux {
	t.Helper()
	opts := defaultOpts()
	opts.SshdDir = t.TempDir()
	opts.EnvNamePath = filepath.Join(t.TempDir(), "env-name")
	opts.Sshd = true
	opts.HttpsPorts = []contracts.WorkerHttpsPort{{Port: 5000, PodPort: 44560}}
	rt := readyRuntimeWith(opts, &internaltest.FakeSessions{
		OpResult: contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning},
	})
	// Drive the unified + headless routes through a scripted FakeDrive: a zero-value FakeDrive returns
	// each op's declared success status (create 200, send 202, response 200, log 200, interrupt 204,
	// status 200, end 204, list 200) with no real engine (so the probe never touches the state dir).
	rt.Drive = &internaltest.FakeDrive{}
	mux, ok := server.New(rt).(*http.ServeMux)
	if !ok {
		t.Fatalf("server.New no longer returns an *http.ServeMux; the probe reads the matched pattern off it")
	}
	return mux
}

// observeMismatches drives the live mux once per route with a valid bearer token and returns a
// mismatch string for every route the mux serves under another pattern than the fixture's own
// method and path, and for every route whose observed status differs from the fixture's declared
// status. The pattern is what catches a literal /sessions/<x> row the mux does not register: GET
// falls through to GET /sessions/{name}, which the probe's FakeDrive answers 200. It deliberately
// does NOT call t.Errorf, so the negative self-check can count mismatches without failing the test.
func observeMismatches(mux *http.ServeMux, token string, routes []routeSpec) []string {
	var mismatches []string
	for _, route := range routes {
		// {name} → an auto-assigned session name; {verb} → a valid execution verb (an invalid verb is a
		// 404, which would spuriously mismatch the fixture's declared 200 for POST /projects/{verb}).
		concrete := strings.ReplaceAll(route.Path, "{name}", "claude")
		concrete = strings.ReplaceAll(concrete, "{verb}", "build")
		var body io.Reader
		if route.Body != nil {
			body = bytes.NewReader(route.Body)
		}
		req := httptest.NewRequest(route.Method, concrete, body)
		req.Header.Set("Authorization", "Bearer "+token)
		// Drive every probe with an already-canceled request context. The one SSE handler
		// (notifyHandler) writes 200 then parks on ctx.Done(); a canceled context makes that the
		// sole ready select case -> immediate clean 200 return, no park. The other surface-③
		// handlers never read r.Context(), so a canceled context is transparent to them. Applying
		// it uniformly (rather than special-casing the /notifications literal) keeps the probe from
		// hanging if the SSE route is ever renamed in both the mux and the fixture together.
		ctx, cancel := context.WithCancel(req.Context())
		cancel()
		req = req.WithContext(ctx)
		if _, pattern := mux.Handler(req); pattern != route.Method+" "+route.Path {
			mismatches = append(mismatches, fmt.Sprintf(
				"%s %s: served by pattern %q, fixture declares %q",
				route.Method, concrete, pattern, route.Method+" "+route.Path))
		}
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req)
		if rec.Code != route.Status {
			mismatches = append(mismatches, fmt.Sprintf(
				"%s %s: observed %d, fixture declares %d", route.Method, concrete, rec.Code, route.Status))
		}
	}
	return mismatches
}

// TestSurface3RouteInventory (CN-07 Go half) asserts the live server.New mux serves every one of
// the contract routes in the shared fixture at exactly its declared success status (slice 075 adds
// the unified GET /sessions/{name} + the five /sessions/headless drive routes). GET /healthz is not a
// contract route (kubelet-facing) and is not in the fixture, so it is not probed.
func TestSurface3RouteInventory(t *testing.T) {
	routes := loadRoutes(t)
	h := routeInventoryRuntime(t)
	for _, m := range observeMismatches(h, authToken, routes) {
		t.Errorf("%s", m)
	}
}

// TestSurface3RouteInventory_NegativeSelfCheck proves the probe reds on every one-sided-change
// class CN-07 must catch: a flipped declared status, a renamed path, and a literal /sessions/<x> row
// the mux does not register. It mutates an in-memory copy of the fixture (the on-disk fixture is
// untouched) and asserts observeMismatches reports at least one mismatch for each mutation.
func TestSurface3RouteInventory_NegativeSelfCheck(t *testing.T) {
	routes := loadRoutes(t)
	h := routeInventoryRuntime(t)

	// (a) One-sided STATUS flip: the fixture declares 204 for GET /status, which the live handler
	// serves at 200 -> mismatch.
	flipped := mutateStatus(routes, http.MethodGet, "/status", http.StatusNoContent)
	if got := observeMismatches(h, authToken, flipped); len(got) == 0 {
		t.Errorf("flipped-status fixture produced no mismatch; the probe would not catch a one-sided status change")
	}

	// (b) One-sided PATH rename: the fixture points GET at /statuz, which the mux does not register
	// -> live 404 != declared 200 -> mismatch.
	renamed := mutatePath(routes, http.MethodGet, "/status", "/statuz")
	if got := observeMismatches(h, authToken, renamed); len(got) == 0 {
		t.Errorf("renamed-path fixture produced no mismatch; the probe would not catch a one-sided route rename")
	}

	// (c) A literal row the mux does not register under /sessions/: GET /sessions/retired falls
	// through to GET /sessions/{name}, which answers the declared 200 -> only the matched pattern
	// differs.
	unregistered := append(append([]routeSpec(nil), routes...),
		routeSpec{Method: http.MethodGet, Path: "/sessions/retired", Status: http.StatusOK})
	if got := observeMismatches(h, authToken, unregistered); len(got) == 0 {
		t.Errorf("unregistered /sessions/<x> row produced no mismatch; the probe would not catch a dropped literal route the {name} route shadows")
	}
}

// mutateStatus returns an independent copy of routes with the matching route's declared status
// replaced (the on-disk fixture is never touched).
func mutateStatus(routes []routeSpec, method, path string, status int) []routeSpec {
	out := append([]routeSpec(nil), routes...)
	for i := range out {
		if out[i].Method == method && out[i].Path == path {
			out[i].Status = status
		}
	}
	return out
}

// mutatePath returns an independent copy of routes with the matching route's path renamed.
func mutatePath(routes []routeSpec, method, oldPath, newPath string) []routeSpec {
	out := append([]routeSpec(nil), routes...)
	for i := range out {
		if out[i].Method == method && out[i].Path == oldPath {
			out[i].Path = newPath
		}
	}
	return out
}
