package controllerclient_test

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// The check hits POST /environments/{envId}/manifest-check with the self-action token as the bearer
// and a JSON body carrying the repo and the file's text unchanged; a 204 is acceptance.
func TestCheckManifestBearerRequestShapingAndAcceptance(t *testing.T) {
	const text = "cwd: KubeCoder\ntools:\n  - use: \"python\"\n"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			t.Errorf("method = %s, want POST", r.Method)
		}
		if r.URL.Path != "/environments/env-abc/manifest-check" {
			t.Errorf("path = %q, want /environments/env-abc/manifest-check", r.URL.Path)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer env-abc.secret" {
			t.Errorf("Authorization = %q, want the self-action bearer", got)
		}
		if got := r.Header.Get("Content-Type"); got != "application/json" {
			t.Errorf("Content-Type = %q, want application/json", got)
		}
		raw, _ := io.ReadAll(r.Body)
		var body map[string]any
		if err := json.Unmarshal(raw, &body); err != nil {
			t.Errorf("body is not JSON: %v\n%s", err, raw)
		}
		if len(body) != 2 || body["repo"] != "KubeCoderApp/KubeCoder" || body["manifest"] != text {
			t.Errorf("body = %v, want exactly the repo and the manifest text", body)
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, "env-abc.secret").CheckManifest("env-abc", "KubeCoderApp/KubeCoder", text)
	if res.Status != controllerclient.LifecycleOK {
		t.Errorf("Status = %v, want LifecycleOK", res.Status)
	}
}

// Every non-2xx classifies as the lifecycle verbs' does, the problem document decoded: restart's two
// composition refusals are refusals here too, and a 503 with no document is the controller being
// unreachable, not a refusal.
func TestCheckManifestFailuresClassifyAsRestartsDo(t *testing.T) {
	problem := func(status int, body string) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(status)
			_, _ = w.Write([]byte(body))
		}
	}
	for name, tc := range map[string]struct {
		handler http.HandlerFunc
		want    controllerclient.LifecycleStatus
		detail  string
	}{
		"422": {
			problem(422, `{"type":"validation-error","title":"the environment's configuration was refused","detail":"toolchain 'ghost' is not in the catalog"}`),
			controllerclient.LifecycleRefused, "toolchain 'ghost' is not in the catalog",
		},
		"503 with a document": {
			problem(503, `{"type":"secret-catalog-unavailable","title":"the secret catalog is unavailable","detail":"kubecoder-secret-catalog"}`),
			controllerclient.LifecycleRefused, "kubecoder-secret-catalog",
		},
		"503 without one": {
			func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) },
			controllerclient.LifecycleUnavailable, "",
		},
		"403": {problem(403, `{"type":"forbidden","title":"self-action not permitted for this principal"}`), controllerclient.LifecycleForbidden, ""},
		"404": {problem(404, `{"type":"not-found","title":"environment not found"}`), controllerclient.LifecycleOther, ""},
		"401": {problem(401, `{"type":"unauthenticated","title":"Missing or invalid API token"}`), controllerclient.LifecycleOther, ""},
	} {
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewServer(tc.handler)
			defer srv.Close()

			res := controllerclient.New(srv.URL, "env-abc.secret").CheckManifest("env-abc", "KubeCoderApp/KubeCoder", "cwd: KubeCoder\n")
			if res.Status != tc.want {
				t.Errorf("Status = %v, want %v", res.Status, tc.want)
			}
			if res.Problem.Detail != tc.detail {
				t.Errorf("Problem.Detail = %q, want %q", res.Problem.Detail, tc.detail)
			}
		})
	}
}

// No controller at all is a transport failure carrying the dial error.
func TestCheckManifestWithNoControllerIsATransportFailure(t *testing.T) {
	srv := httptest.NewServer(http.NotFoundHandler())
	url := srv.URL
	srv.Close()

	res := controllerclient.New(url, "env-abc.secret").CheckManifest("env-abc", "KubeCoderApp/KubeCoder", "cwd: KubeCoder\n")
	if res.Status != controllerclient.LifecycleTransport || res.Err == nil {
		t.Errorf("res = %+v, want LifecycleTransport with the dial error", res)
	}
}
