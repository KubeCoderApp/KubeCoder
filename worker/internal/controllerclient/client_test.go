package controllerclient_test

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

const (
	testEnvID = "pvginkel-designassistant-a3efb1"
	testToken = "pvginkel-designassistant-a3efb1.s3cret"
)

// lifecycleCalls is the pair under test: each verb, the route it must POST to, and the client method
// that issues it. Both are REQUEST-LESS, so the assertions are shared wholesale.
var lifecycleCalls = []struct {
	verb string
	path string
	call func(*controllerclient.HTTPClient) controllerclient.LifecycleResponse
}{
	{"restart", "/environments/" + testEnvID + "/restart",
		func(c *controllerclient.HTTPClient) controllerclient.LifecycleResponse { return c.Restart(testEnvID) }},
	{"stop", "/environments/" + testEnvID + "/stop",
		func(c *controllerclient.HTTPClient) controllerclient.LifecycleResponse { return c.Stop(testEnvID) }},
}

// Each verb POSTs to its own route with the self-action-token bearer and NO body at all — there is
// nothing to choose, so a request body would be a mode by another name.
func TestLifecycleRequestShaping(t *testing.T) {
	for _, lc := range lifecycleCalls {
		t.Run(lc.verb, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					t.Errorf("method = %s, want POST", r.Method)
				}
				if r.URL.Path != lc.path {
					t.Errorf("path = %q, want %q", r.URL.Path, lc.path)
				}
				if got := r.Header.Get("Authorization"); got != "Bearer "+testToken {
					t.Errorf("Authorization = %q, want Bearer <self-action-token>", got)
				}
				body, _ := io.ReadAll(r.Body)
				if len(body) != 0 {
					t.Errorf("body = %q, want none (the verbs are request-less)", body)
				}
				w.WriteHeader(http.StatusAccepted)
				_, _ = w.Write([]byte(`{"envId":"` + testEnvID + `","status":"running"}`))
			}))
			defer srv.Close()

			if res := lc.call(controllerclient.New(srv.URL, testToken)); res.Status != controllerclient.LifecycleOK {
				t.Fatalf("status = %v, want LifecycleOK", res.Status)
			}
		})
	}
}

// Every 2xx is acceptance: restart always answers 202, stop answers 200 for an already-stopped env,
// and the Environment body is not decoded — a malformed one cannot turn success into a failure.
func TestLifecycleEvery2xxIsAccepted(t *testing.T) {
	for _, code := range []int{http.StatusOK, http.StatusAccepted} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(code)
			_, _ = w.Write([]byte(`not json`))
		}))
		res := controllerclient.New(srv.URL, testToken).Stop(testEnvID)
		srv.Close()
		if res.Status != controllerclient.LifecycleOK {
			t.Errorf("status for %d = %v, want LifecycleOK", code, res.Status)
		}
	}
}

// The three refusal statuses classify as LifecycleRefused and carry the problem's title AND detail —
// the 422's detail is the composition error, which is the whole reason these verbs exist.
func TestLifecycleRefusalsCarryTitleAndDetail(t *testing.T) {
	cases := []struct {
		code   int
		body   string
		title  string
		detail string
	}{
		{http.StatusConflict, `{"type":"conflict","status":409,"title":"environment is not running"}`,
			"environment is not running", ""},
		{http.StatusConflict, `{"type":"admission-blocked","status":409,"title":"node srvk8s4 has no environment limit configured","detail":"Add controllerConfig.nodes.srvk8s4.maxEnvironments to the chart values and redeploy."}`,
			"node srvk8s4 has no environment limit configured", "Add controllerConfig.nodes.srvk8s4.maxEnvironments to the chart values and redeploy."},
		{http.StatusUnprocessableEntity, `{"type":"validation-error","status":422,"title":".kubecoder/config.yaml is invalid","detail":"services.pg: unknown catalog entry"}`,
			".kubecoder/config.yaml is invalid", "services.pg: unknown catalog entry"},
		{http.StatusServiceUnavailable, `{"type":"secret-catalog-unavailable","status":503,"title":"the secret catalog is unavailable","detail":"try again shortly"}`,
			"the secret catalog is unavailable", "try again shortly"},
	}
	for _, c := range cases {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(c.code)
			_, _ = w.Write([]byte(c.body))
		}))
		res := controllerclient.New(srv.URL, testToken).Restart(testEnvID)
		srv.Close()
		if res.Status != controllerclient.LifecycleRefused {
			t.Errorf("status for %d = %v, want LifecycleRefused", c.code, res.Status)
		}
		if res.Problem.Title != c.title || res.Problem.Detail != c.detail {
			t.Errorf("%d decoded (%q,%q), want (%q,%q)", c.code, res.Problem.Title, res.Problem.Detail, c.title, c.detail)
		}
		if !res.Problem.Document {
			t.Errorf("%d must be reported as carrying a problem document", c.code)
		}
		if res.HTTPStatus != c.code {
			t.Errorf("HTTPStatus = %d, want %d", res.HTTPStatus, c.code)
		}
	}
}

// The at-cap `admission-blocked` refusal passes NO detail: its whole substance is the three
// extension members (the wire contract's canonical problem document), so a decode that drops them
// leaves `kc env restart` with a bare title and no counts.
func TestAtCapRefusalCarriesItsExtensionMembers(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"type":"admission-blocked","title":"node srvk8s4 is at its environment limit","status":409,` +
			`"node":"srvk8s4","runningEnvironments":5,"maxEnvironments":5}`))
	}))
	defer srv.Close()

	p := controllerclient.New(srv.URL, testToken).Restart(testEnvID).Problem
	if p.Type != "admission-blocked" || p.Node != "srvk8s4" {
		t.Fatalf("type/node = %q/%q, want admission-blocked/srvk8s4", p.Type, p.Node)
	}
	if p.RunningEnvironments == nil || *p.RunningEnvironments != 5 ||
		p.MaxEnvironments == nil || *p.MaxEnvironments != 5 {
		t.Errorf("counts = %v/%v, want 5/5", p.RunningEnvironments, p.MaxEnvironments)
	}
	if p.OverflowEnvironments != 0 || p.ExemptEnvironments != 0 {
		t.Errorf("overflow/exempt = %d/%d, want 0/0 — the answer carries neither", p.OverflowEnvironments, p.ExemptEnvironments)
	}
	if p.Detail != "" {
		t.Errorf("detail = %q, want none — the controller sends none for this refusal", p.Detail)
	}
}

// While timer overflow slots are in use (slice 240) the at-cap refusal says how many of the node's
// environments sit on one, beside the slot count that already includes them.
func TestAtCapRefusalCarriesTheOverflowInUse(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"type":"admission-blocked","title":"node srvk8s4 is at its environment limit","status":409,` +
			`"node":"srvk8s4","runningEnvironments":9,"maxEnvironments":8,"overflowEnvironments":1,"overflowSlots":2}`))
	}))
	defer srv.Close()

	p := controllerclient.New(srv.URL, testToken).Restart(testEnvID).Problem
	if p.OverflowEnvironments != 1 {
		t.Errorf("overflow = %d, want 1", p.OverflowEnvironments)
	}
}

// The at-cap refusal counts the node's capacity-exempt environments (slice 246) apart from the slot
// count, which includes none of them.
func TestAtCapRefusalCarriesTheExemptEnvironments(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"type":"admission-blocked","title":"node srvk8s4 is at its environment limit","status":409,` +
			`"node":"srvk8s4","runningEnvironments":5,"maxEnvironments":5,"overflowEnvironments":0,"overflowSlots":2,"exemptEnvironments":2}`))
	}))
	defer srv.Close()

	p := controllerclient.New(srv.URL, testToken).Restart(testEnvID).Problem
	if p.ExemptEnvironments != 2 {
		t.Errorf("exempt = %d, want 2", p.ExemptEnvironments)
	}
}

// A node capped at zero refuses at zero running, so an absent count and a zero one are different
// facts: the counts decode as pointers and an answer that omits them leaves them nil.
func TestAtCapExtensionsAreAbsentWhenTheAnswerOmitsThem(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"type":"admission-blocked","title":"node srvk8s4 has no environment limit configured","status":409,"node":"srvk8s4"}`))
	}))
	defer srv.Close()

	p := controllerclient.New(srv.URL, testToken).Restart(testEnvID).Problem
	if p.RunningEnvironments != nil || p.MaxEnvironments != nil {
		t.Errorf("counts = %v/%v, want both nil", p.RunningEnvironments, p.MaxEnvironments)
	}
}

// The controller mid-roll: the ingress answers a bare 503 with an HTML page and nothing behind it
// considered the request. That is unreachable, not a refusal — folding it into LifecycleRefused on
// the status code alone is what made `kc env restart` exit 3 where `env sync` exited 1 (#558). The
// tolerant read stands: the body decodes to an empty document rather than failing the call.
func TestDocumentlessServiceUnavailableIsUnavailable(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`<html>no backend</html>`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).Restart(testEnvID)
	if res.Status != controllerclient.LifecycleUnavailable {
		t.Fatalf("status = %v, want LifecycleUnavailable", res.Status)
	}
	if res.Problem.Document {
		t.Error("an HTML error page must not be reported as carrying a problem document")
	}
	if res.Problem.Title != "" || res.HTTPStatus != http.StatusServiceUnavailable {
		t.Errorf("decoded (%q, %d), want an empty title and the status preserved", res.Problem.Title, res.HTTPStatus)
	}
}

// The other three verbs meet the same bare 503 and classify it the same way — the fleet agreeing on
// what a document-less 503 means is the whole point of applying it uniformly.
func TestDocumentlessServiceUnavailableIsUniformAcrossTheVerbs(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`<html>no backend</html>`))
	}))
	defer srv.Close()

	c := controllerclient.New(srv.URL, testToken)
	if res := c.Stop(testEnvID); res.Status != controllerclient.LifecycleUnavailable {
		t.Errorf("stop = %v, want LifecycleUnavailable", res.Status)
	}
	if res := c.Rename(testEnvID, "n"); res.Status != controllerclient.RenameStatusUnavailable {
		t.Errorf("rename = %v, want RenameStatusUnavailable", res.Status)
	}
	if res := c.Catalog(); res.Status != controllerclient.CatalogUnavailable {
		t.Errorf("catalog = %v, want CatalogUnavailable", res.Status)
	}
	if res := c.SelfRead(testEnvID); res.Status != controllerclient.EnvReadUnavailable {
		t.Errorf("self-read = %v, want EnvReadUnavailable", res.Status)
	}
	if res := c.ListTimers(testEnvID); res.Status != controllerclient.LifecycleUnavailable {
		t.Errorf("timer list = %v, want LifecycleUnavailable", res.Status)
	}
	if res := c.CreateTimer(testEnvID, controllerclient.CreateTimerRequest{}); res.Status != controllerclient.LifecycleUnavailable {
		t.Errorf("timer create = %v, want LifecycleUnavailable", res.Status)
	}
	if res := c.DeleteTimer(testEnvID, "x"); res.Status != controllerclient.LifecycleUnavailable {
		t.Errorf("timer delete = %v, want LifecycleUnavailable", res.Status)
	}
}

// `secret-catalog-unavailable` is a real 503 the controller composes and sends as a problem
// document: the env considered the request and said no. It keeps the class it already had at every
// verb — a refusal at the two lifecycle verbs, the other-status bucket at the three that never
// contracted to render it — because the document, not the status code, is what tells the two 503s
// apart.
func TestServiceUnavailableWithAProblemDocumentKeepsItsClass(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"type":"secret-catalog-unavailable","status":503,"title":"the secret catalog is unavailable","detail":"try again shortly"}`))
	}))
	defer srv.Close()

	c := controllerclient.New(srv.URL, testToken)
	if res := c.Restart(testEnvID); res.Status != controllerclient.LifecycleRefused {
		t.Errorf("restart = %v, want LifecycleRefused", res.Status)
	}
	if res := c.Rename(testEnvID, "n"); res.Status != controllerclient.RenameStatusOther {
		t.Errorf("rename = %v, want RenameStatusOther", res.Status)
	}
	if res := c.Catalog(); res.Status != controllerclient.CatalogOther {
		t.Errorf("catalog = %v, want CatalogOther", res.Status)
	}
	if res := c.SelfRead(testEnvID); res.Status != controllerclient.EnvReadOther {
		t.Errorf("self-read = %v, want EnvReadOther", res.Status)
	}
}

// The one signal that tells a curated problem document from an incidental JSON body carrying a
// `detail` key is the media type. FastAPI's own {"detail": "Not Found"} — what the controller's
// router answers for a path no route matches, before any handler runs — is application/json, so it
// is NOT the controller's curated prose and must not land in the slot reserved for it.
func TestIncidentalJSONIsNotAProblemDocument(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusNotFound)
		_, _ = w.Write([]byte(`{"detail":"Not Found"}`))
	}))
	defer srv.Close()

	res := controllerclient.New(srv.URL, testToken).Restart(testEnvID)
	if res.Problem.Document {
		t.Error("an application/json body must not be reported as carrying a problem document")
	}
	if res.Problem.Detail != "" || res.Problem.Title != "" {
		t.Errorf("decoded (%q,%q), want both empty", res.Problem.Title, res.Problem.Detail)
	}
	if res.HTTPStatus != http.StatusNotFound {
		t.Errorf("HTTPStatus = %d, want 404", res.HTTPStatus)
	}
}

// The gate matches a MEDIA TYPE, not a raw header string: a charset parameter still means
// problem+json.
func TestProblemMediaTypeToleratesParameters(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json; charset=utf-8")
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"type":"conflict","status":409,"title":"environment is not running"}`))
	}))
	defer srv.Close()

	p := controllerclient.New(srv.URL, testToken).Restart(testEnvID).Problem
	if !p.Document || p.Title != "environment is not running" {
		t.Errorf("decoded (%v,%q), want the document with its title", p.Document, p.Title)
	}
}

// A 403 is its own outcome (the self-action whitelist), never folded into the refusal.
func TestLifecycleForbidden(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusForbidden)
		_, _ = w.Write([]byte(`{"type":"forbidden","status":403,"title":"self-action not permitted for this principal"}`))
	}))
	defer srv.Close()

	if res := controllerclient.New(srv.URL, testToken).Stop(testEnvID); res.Status != controllerclient.LifecycleForbidden {
		t.Fatalf("status = %v, want LifecycleForbidden", res.Status)
	}
}

// Any other non-2xx classifies as LifecycleOther with the code preserved — and still surfaces the
// problem document when the answer carried one.
func TestLifecycleOtherStatusPreservesCode(t *testing.T) {
	for _, code := range []int{http.StatusInternalServerError, http.StatusUnauthorized, http.StatusNotFound} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(code)
			_, _ = w.Write([]byte(`{"title":"boom"}`))
		}))
		res := controllerclient.New(srv.URL, testToken).Restart(testEnvID)
		srv.Close()
		if res.Status != controllerclient.LifecycleOther {
			t.Errorf("status for %d = %v, want LifecycleOther", code, res.Status)
		}
		if res.HTTPStatus != code || res.Problem.Title != "boom" {
			t.Errorf("decoded (%d,%q), want (%d,boom)", res.HTTPStatus, res.Problem.Title, code)
		}
	}
}

// A base URL pointing at a closed server (no HTTP response) classifies as LifecycleTransport.
func TestLifecycleTransportFailure(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	url := srv.URL
	srv.Close() // close before the call so the dial fails — no HTTP response.

	res := controllerclient.New(url, testToken).Restart(testEnvID)
	if res.Status != controllerclient.LifecycleTransport {
		t.Fatalf("status = %v, want LifecycleTransport for an unreachable controller", res.Status)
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
// the `case 422, 409:` fold.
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

// Every non-2xx rename answer carries the controller's own words: it has already told the refusals
// apart (an invalid name, a name in use, an env being deleted), so the caller quotes it instead of
// guessing between them (#478).
func TestRenameDecodesTheProblemDocument(t *testing.T) {
	cases := []struct {
		code   int
		body   string
		status controllerclient.RenameStatus
		title  string
		detail string
	}{
		{http.StatusUnprocessableEntity,
			`{"type":"validation-error","status":422,"title":"that display name is not allowed","detail":"a name may hold letters, digits, spaces and dashes"}`,
			controllerclient.RenameStatusRefused, "that display name is not allowed",
			"a name may hold letters, digits, spaces and dashes"},
		{http.StatusConflict,
			`{"type":"conflict","status":409,"title":"another environment already uses that name"}`,
			controllerclient.RenameStatusRefused, "another environment already uses that name", ""},
		{http.StatusInternalServerError,
			`{"type":"internal","status":500,"title":"the controller hit an unexpected error","detail":"retry it"}`,
			controllerclient.RenameStatusOther, "the controller hit an unexpected error", "retry it"},
	}
	for _, c := range cases {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(c.code)
			_, _ = w.Write([]byte(c.body))
		}))
		res := controllerclient.New(srv.URL, testToken).Rename(testEnvID, "bad")
		srv.Close()
		if res.Status != c.status {
			t.Errorf("status for %d = %v, want %v", c.code, res.Status, c.status)
		}
		if res.Problem.Title != c.title || res.Problem.Detail != c.detail {
			t.Errorf("%d decoded (%q,%q), want (%q,%q)", c.code, res.Problem.Title, res.Problem.Detail, c.title, c.detail)
		}
		if res.HTTPStatus != c.code {
			t.Errorf("HTTPStatus = %d, want %d", res.HTTPStatus, c.code)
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
