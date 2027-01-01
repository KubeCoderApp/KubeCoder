package lifecyclecli

import (
	"bytes"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// fakeClient is a scripted controllerclient.LifecycleClient: it returns a canned LifecycleResponse
// and records which method saw which env-id (and whether it was called at all — the precondition
// tests assert it is NOT dialed).
type fakeClient struct {
	resp     controllerclient.LifecycleResponse
	calls    int
	gotVerb  string
	gotEnvId string
}

func (f *fakeClient) Restart(envId string) controllerclient.LifecycleResponse {
	return f.record("restart", envId)
}

func (f *fakeClient) Stop(envId string) controllerclient.LifecycleResponse {
	return f.record("stop", envId)
}

func (f *fakeClient) record(verb, envId string) controllerclient.LifecycleResponse {
	f.calls++
	f.gotVerb = verb
	f.gotEnvId = envId
	return f.resp
}

func newDeps(c controllerclient.LifecycleClient) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	return Deps{EnvId: "env-abc", Client: c, Out: &out, Err: &errb}, &out, &errb
}

// verbs is the table every shared-behaviour case runs over: the two commands differ only in the
// method they reach and the word they lead their messages with.
var verbs = []struct {
	name string
	run  func(Deps) int
}{
	{"restart", Restart},
	{"stop", Stop},
}

// Each verb reaches its OWN client method with this pod's env-id, exits 0, and says so on Out with
// nothing on Err.
func TestAcceptedReachesItsOwnMethod(t *testing.T) {
	for _, v := range verbs {
		t.Run(v.name, func(t *testing.T) {
			fc := &fakeClient{resp: controllerclient.LifecycleResponse{Status: controllerclient.LifecycleOK}}
			d, out, errb := newDeps(fc)

			if code := v.run(d); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if fc.calls != 1 || fc.gotVerb != v.name || fc.gotEnvId != "env-abc" {
				t.Errorf("client called %d times as (%q,%q), want 1 as (%s,env-abc)", fc.calls, fc.gotVerb, fc.gotEnvId, v.name)
			}
			if !strings.Contains(out.String(), v.name+" accepted") {
				t.Errorf("Out must confirm the acceptance; got:\n%s", out.String())
			}
			if errb.Len() != 0 {
				t.Errorf("Err should be empty on success; got: %s", errb.String())
			}
		})
	}
}

// R9's headline: a 422 refusal renders the controller's problem TITLE and DETAIL — the whole
// composition error, verbatim, so the dev fixes the file without leaving the still-running pod.
// A bare `unexpected controller status 422` here would defeat the slice's own recovery story.
func TestRefusalRendersTitleAndDetail(t *testing.T) {
	const detail = "services.postgres: unknown catalog entry 'postgres17'\nports[1].type: 'grpc' is not one of http|https|tcp|udp|tcp/udp"
	for _, v := range verbs {
		t.Run(v.name, func(t *testing.T) {
			fc := &fakeClient{resp: controllerclient.LifecycleResponse{
				Status: controllerclient.LifecycleRefused,
				Problem: controllerclient.Problem{
					Document: true,
					Type:     "validation-error",
					Title:    ".kubecoder/config.yaml is invalid",
					Detail:   detail,
				},
				HTTPStatus: 422,
			}}
			d, out, errb := newDeps(fc)

			if code := v.run(d); code != 3 {
				t.Fatalf("exit = %d, want 3", code)
			}
			s := errb.String()
			if !strings.Contains(s, v.name+" refused: .kubecoder/config.yaml is invalid\n") {
				t.Errorf("the refusal must lead with the problem's title; got:\n%s", s)
			}
			// Asserted WHOLE: a truncated or reworded detail is the failure this test exists to catch.
			if !strings.Contains(s, detail) {
				t.Errorf("the refusal must carry the detail verbatim; got:\n%s", s)
			}
			if out.Len() != 0 {
				t.Errorf("Out should be empty on a refusal; got: %s", out.String())
			}
		})
	}
}

// A detail-less refusal (the 409s: `conflict` not-running and `admission-blocked`) prints the title
// alone rather than a blank line.
func TestRefusalWithoutDetailPrintsTitleOnly(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.LifecycleResponse{
		Status:     controllerclient.LifecycleRefused,
		Problem:    controllerclient.Problem{Document: true, Type: "conflict", Title: "environment is not running"},
		HTTPStatus: 409,
	}}
	d, _, errb := newDeps(fc)

	if code := Restart(d); code != 3 {
		t.Fatalf("exit = %d, want 3", code)
	}
	if got := errb.String(); got != "restart refused: environment is not running\n" {
		t.Errorf("stderr = %q, want the title line alone", got)
	}
}

// The at-cap refusal is the one the operator meets when the node is full, and the controller sends
// it with NO detail — only its three extension members. `kc env restart` must state the counts
// rather than the bare title, which is all the operator saw before.
func TestAtCapRefusalRendersTheCounts(t *testing.T) {
	running, cap_ := 5, 5
	fc := &fakeClient{resp: controllerclient.LifecycleResponse{
		Status: controllerclient.LifecycleRefused,
		Problem: controllerclient.Problem{
			Document:            true,
			Type:                "admission-blocked",
			Title:               "node srvk8s4 is at its environment limit",
			Node:                "srvk8s4",
			RunningEnvironments: &running,
			MaxEnvironments:     &cap_,
		},
		HTTPStatus: 409,
	}}
	d, _, errb := newDeps(fc)

	if code := Restart(d); code != 3 {
		t.Fatalf("exit = %d, want 3", code)
	}
	want := "restart refused: node srvk8s4 is at its environment limit\nNode srvk8s4 is at capacity (5/5).\n"
	if got := errb.String(); got != want {
		t.Errorf("stderr = %q, want %q", got, want)
	}
}

// A 503 that carried no problem document is the controller mid-roll, not the env saying no: exit 5
// (unreachable, which reads as retry) rather than the exit 3 that claims the request was considered.
// This is the successor to the pin that asserted exit 3 for it (#558).
func TestDocumentlessUnavailableExitsFiveAsUnreachable(t *testing.T) {
	for _, v := range verbs {
		t.Run(v.name, func(t *testing.T) {
			fc := &fakeClient{resp: controllerclient.LifecycleResponse{
				Status:     controllerclient.LifecycleUnavailable,
				HTTPStatus: 503,
			}}
			d, out, errb := newDeps(fc)

			if code := v.run(d); code != 5 {
				t.Fatalf("exit = %d, want 5", code)
			}
			if got := errb.String(); got != "controller unreachable: "+cliproblem.Unavailable+"\n" {
				t.Errorf("stderr = %q, want the unreachable line naming the bare 503", got)
			}
			if out.Len() != 0 {
				t.Errorf("Out should be empty on a failure; got: %s", out.String())
			}
		})
	}
}

// The two 503s end at different exits, decided by the document and not by the status code: the
// controller's own `secret-catalog-unavailable` refusal exits 3 with its words, and a bare ingress
// 503 exits 5. Driven through the REAL client so the classification and the exit map are both under
// test, not just the mapping half.
func TestTheTwo503sEndAtDifferentExits(t *testing.T) {
	cases := []struct {
		name        string
		contentType string
		body        string
		wantCode    int
		wantErr     string
	}{
		{"the controller's own refusal", "application/problem+json",
			`{"type":"secret-catalog-unavailable","status":503,"title":"the secret catalog is unavailable","detail":"try again shortly"}`,
			3, "restart refused: the secret catalog is unavailable\ntry again shortly\n"},
		{"a bare ingress 503", "text/html", `<html>no backend</html>`,
			5, "controller unreachable: " + cliproblem.Unavailable + "\n"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", tc.contentType)
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(tc.body))
			}))
			defer srv.Close()

			d, _, errb := newDeps(controllerclient.New(srv.URL, "tok"))
			if code := Restart(d); code != tc.wantCode {
				t.Fatalf("exit = %d, want %d", code, tc.wantCode)
			}
			if got := errb.String(); got != tc.wantErr {
				t.Errorf("stderr = %q, want %q", got, tc.wantErr)
			}
		})
	}
}

// A 403 is exit 4 with the authorization message — its own outcome, not folded into the refusal.
func TestForbidden(t *testing.T) {
	for _, v := range verbs {
		t.Run(v.name, func(t *testing.T) {
			fc := &fakeClient{resp: controllerclient.LifecycleResponse{Status: controllerclient.LifecycleForbidden}}
			d, _, errb := newDeps(fc)

			if code := v.run(d); code != 4 {
				t.Fatalf("exit = %d, want 4", code)
			}
			if !strings.Contains(errb.String(), v.name+" forbidden") {
				t.Errorf("forbidden must print a clear stderr message naming the verb; got:\n%s", errb.String())
			}
		})
	}
}

// A transport failure is exit 5, and the message carries the cause.
func TestTransport(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.LifecycleResponse{
		Status: controllerclient.LifecycleTransport,
		Err:    errors.New("dial tcp: connection refused"),
	}}
	d, _, errb := newDeps(fc)

	if code := Stop(d); code != 5 {
		t.Fatalf("exit = %d, want 5", code)
	}
	s := errb.String()
	if !strings.Contains(s, "unreachable") || !strings.Contains(s, "connection refused") {
		t.Errorf("transport message missing the cause; got:\n%s", s)
	}
}

// Any other status is exit 1 — and it too renders the problem document when the answer carried one.
func TestOtherStatus(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.LifecycleResponse{
		Status:     controllerclient.LifecycleOther,
		Problem:    controllerclient.Problem{Document: true, Type: "not-found", Title: "environment not found"},
		HTTPStatus: 404,
	}}
	d, _, errb := newDeps(fc)

	if code := Restart(d); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "restart failed: environment not found") {
		t.Errorf("other-status message must carry the problem's title; got:\n%s", errb.String())
	}
}

// A Deps{LoadErr} returns 1, prints the message to Err, and NEVER dials the client (Client stays nil
// — reaching it would panic, so that it does not is the proof).
func TestPreconditionNeverDialsTheClient(t *testing.T) {
	for _, v := range verbs {
		t.Run(v.name, func(t *testing.T) {
			var errb bytes.Buffer
			d := Deps{LoadErr: "controller self-actions are not configured for this pod: KUBECODER_ENV_TOKEN unset (broken or outdated pod)", Err: &errb}

			if code := v.run(d); code != 1 {
				t.Fatalf("exit = %d, want 1", code)
			}
			if !strings.Contains(errb.String(), "KUBECODER_ENV_TOKEN") {
				t.Errorf("precondition message missing the missing var; got:\n%s", errb.String())
			}
		})
	}
}

// A config.Load failure is the other precondition flavour, and reports the wrapped error.
func TestPreconditionConfigLoadFailed(t *testing.T) {
	var errb bytes.Buffer
	d := Deps{LoadErr: "cannot load env config: decode env.json: boom", Err: &errb}

	if code := Restart(d); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "cannot load env config") {
		t.Errorf("config-load message missing; got:\n%s", errb.String())
	}
}
