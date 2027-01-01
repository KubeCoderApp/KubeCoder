package server_test

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/drive"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/headless"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// kc's client reads a sandboxed create's refusal as the real engine composed it, through the
// localhost front door: the status, the type and the cause naming the path. The same request on a
// pod with the profile and a scope the engine can hold creates the session.
func TestSandboxedCreateRefusalReachesTheClient(t *testing.T) {
	prev := session.SetStateDir(t.TempDir())
	t.Cleanup(func() { session.SetStateDir(prev) })
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	profile := "kubecoder-sandbox"
	withProfile := &config.Config{WorkRoot: "/work", Home: home, Env: contracts.WorkerEnvConfig{Cwd: "proj", SandboxAppArmorProfile: &profile}}
	withoutProfile := &config.Config{WorkRoot: "/work", Home: home, Env: contracts.WorkerEnvConfig{Cwd: "proj"}}

	for _, tc := range []struct {
		name   string
		cfg    *config.Config
		req    contracts.HeadlessCreateRequest
		status int
		typ    contracts.ProblemType
		title  string
	}{
		{"no profile", withoutProfile, contracts.HeadlessCreateRequest{Sandbox: true},
			http.StatusConflict, contracts.ProblemTypeCapabilityUnavailable,
			"sandboxing is not enabled for this environment: its pod was composed without controllerConfig.sandboxAppArmorProfile; restart the environment once that key is set"},
		{"relative writable dir", withProfile, contracts.HeadlessCreateRequest{Cwd: &home, SandboxWritableDirs: []string{"out"}},
			http.StatusBadRequest, contracts.ProblemTypeValidationError,
			`invalid sandbox scope: sandboxWritableDirs entry "out" is not an absolute path`},
		{"read-only cwd is $HOME", withProfile, contracts.HeadlessCreateRequest{Cwd: &home, SandboxReadOnlyCwd: true},
			http.StatusBadRequest, contracts.ProblemTypeValidationError,
			"invalid sandbox scope: the read-only cwd " + home + " is also a writable root, $HOME"},
		{"accepted", withProfile, contracts.HeadlessCreateRequest{Cwd: &home, Sandbox: true},
			http.StatusOK, "", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			authority := session.NewNameAuthority()
			rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{}, &internaltest.FakeSessions{})
			rt.Drive = drive.New(&internaltest.FakeSessions{}, headless.NewEngine(tc.cfg, authority), authority)
			srv := httptest.NewServer(server.NewLocal(rt))
			defer srv.Close()

			snap, err := localclient.NewWithBaseURL(srv.URL).CreateHeadless(tc.req)
			if tc.status == http.StatusOK {
				if err != nil || snap.Name == "" {
					t.Fatalf("CreateHeadless = %+v, %v; want a created session", snap, err)
				}
				return
			}
			var refusal *localclient.RefusalError
			if !errors.As(err, &refusal) {
				t.Fatalf("CreateHeadless = %v (%T), want a *RefusalError", err, err)
			}
			p := refusal.Problem
			if p.Status != tc.status || p.Type != string(tc.typ) || p.Title != tc.title {
				t.Errorf("refusal = %d %s %q, want %d %s %q", p.Status, p.Type, p.Title, tc.status, tc.typ, tc.title)
			}
		})
	}
}
