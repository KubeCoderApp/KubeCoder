package controllerclient_test

import (
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// The image-drift read hits GET /environments/{envId}/image-drift with the self-action token as the
// bearer, and a 200 decodes its stale rows, a container's and an image volume's alike.
func TestImageDriftBearerRequestShapingAndDecode(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("method = %s, want GET", r.Method)
		}
		if r.URL.Path != "/environments/env-abc/image-drift" {
			t.Errorf("path = %q, want /environments/env-abc/image-drift", r.URL.Path)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer env-abc.secret" {
			t.Errorf("Authorization = %q, want the self-action bearer", got)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"stale": [
				{ "kind": "container", "name": "aac-tools", "image": "registry:5000/aac-tools:latest" },
				{ "kind": "image-volume", "name": "home-local", "image": "registry:5000/local-home:latest" }
			],
			"unchecked": [ { "kind": "container", "name": "kaniko", "image": "registry:5000/kaniko:debug" } ]
		}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, "env-abc.secret").ImageDrift("env-abc")
	want := controllerclient.ImageDriftResponse{
		OK: true,
		Stale: []controllerclient.ComposedImage{
			{Kind: controllerclient.ImageCarrierContainer, Name: "aac-tools", Image: "registry:5000/aac-tools:latest"},
			{Kind: controllerclient.ImageCarrierImageVolume, Name: "home-local", Image: "registry:5000/local-home:latest"},
		},
	}
	if !reflect.DeepEqual(res, want) {
		t.Errorf("ImageDrift = %+v, want %+v", res, want)
	}
}

// Every outcome but a decoded 200 is not OK — an older controller's 404, a fault, a malformed body,
// no controller at all — so describe has nothing to report rather than an error to print.
func TestImageDriftAnythingButA200IsNotOK(t *testing.T) {
	for name, handler := range map[string]http.HandlerFunc{
		"404": func(w http.ResponseWriter, r *http.Request) { http.NotFound(w, r) },
		"503": func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) },
		"malformed": func(w http.ResponseWriter, r *http.Request) {
			_, _ = w.Write([]byte(`{"stale": "nope"`))
		},
	} {
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewServer(handler)
			defer srv.Close()
			if res := controllerclient.New(srv.URL, "tok").ImageDrift("env-abc"); res.OK {
				t.Errorf("ImageDrift = %+v, want not OK", res)
			}
		})
	}

	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	url := srv.URL
	srv.Close()
	if res := controllerclient.New(url, "tok").ImageDrift("env-abc"); res.OK {
		t.Errorf("ImageDrift with no controller = %+v, want not OK", res)
	}
}
