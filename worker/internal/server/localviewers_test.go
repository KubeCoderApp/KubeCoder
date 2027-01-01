package server_test

import (
	"net/http"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
)

// viewerHandler builds the localhost handler over a runtime whose viewer-presence seam is the
// returned recording fake (no token — the localhost surface is unauthenticated).
func viewerHandler() (http.Handler, *internaltest.FakeViewers) {
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{}, &internaltest.FakeSessions{})
	viewers := &internaltest.FakeViewers{}
	rt.Viewers = viewers
	return server.NewLocal(rt), viewers
}

// A window's report reaches Viewers.Claim with its PIDs decoded, and the handler answers 204.
func TestLocalViewersDecodesAndClaims(t *testing.T) {
	h, viewers := viewerHandler()
	rec := doBody(t, h, "POST", "/local/viewers", `{"pids":[6415,6528]}`)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", rec.Code)
	}
	if len(viewers.Claims) != 1 {
		t.Fatalf("Claim calls = %d, want 1", len(viewers.Claims))
	}
	got := viewers.Claims[0]
	if len(got) != 2 || got[0] != 6415 || got[1] != 6528 {
		t.Errorf("claimed pids = %v, want [6415 6528]", got)
	}
}

// Several windows report independently: each report is claimed on its own, so the worker unions
// them rather than one window's snapshot replacing another's.
func TestLocalViewersReportsAreIndependent(t *testing.T) {
	h, viewers := viewerHandler()
	doBody(t, h, "POST", "/local/viewers", `{"pids":[100]}`)
	doBody(t, h, "POST", "/local/viewers", `{"pids":[200]}`)
	if len(viewers.Claims) != 2 {
		t.Fatalf("Claim calls = %d, want one per report", len(viewers.Claims))
	}
	if len(viewers.Claims[0]) != 1 || viewers.Claims[0][0] != 100 ||
		len(viewers.Claims[1]) != 1 || viewers.Claims[1][0] != 200 {
		t.Errorf("claims = %v, want [[100] [200]]", viewers.Claims)
	}
}

// A malformed / empty / PID-less body is decoded forgivingly: 204 with nothing claimed, never a 4xx
// — a garbled report can never make the worker refuse; those clients simply age out.
func TestLocalViewersForgivesMalformedBody(t *testing.T) {
	for _, body := range []string{``, `{not json`, `{}`, `{"pids":[]}`} {
		h, viewers := viewerHandler()
		rec := doBody(t, h, "POST", "/local/viewers", body)
		if rec.Code != http.StatusNoContent {
			t.Fatalf("body %q: status = %d, want 204 (forgiving decode, no 4xx)", body, rec.Code)
		}
		if len(viewers.Claims) != 1 || len(viewers.Claims[0]) != 0 {
			t.Errorf("body %q: claims = %v, want one call claiming nothing", body, viewers.Claims)
		}
	}
}

// The viewer-report route is mounted ONLY on the localhost mux — the same request against the
// surface-③ pod-IP mux is 404 (the bind is the boundary; the route is never added there).
func TestLocalViewersRouteNotMountedOnSurface3(t *testing.T) {
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true}, &internaltest.FakeSessions{})
	rt = readyWith(rt)
	rec := doBody(t, server.New(rt), "POST", "/local/viewers", `{"pids":[6415]}`)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("/local/viewers on surface-③ mux = %d, want 404 (not mounted)", rec.Code)
	}
}
