package server_test

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
)

// httpsHandler is a ready surface ③ whose HTTPS capability is the given fake. It composes no sshd, so
// whatever passes here passes with sshd switched off.
func httpsHandler(fake *internaltest.FakeHttps) http.Handler {
	rt := readyRuntime(defaultOpts())
	rt.Https = fake
	return server.New(rt)
}

// assertProblem checks rec is a problem+json answer of the given status and type.
func assertProblem(t *testing.T, rec *httptest.ResponseRecorder, status int, typ contracts.ProblemType) {
	t.Helper()
	if rec.Code != status {
		t.Fatalf("status = %d, want %d", rec.Code, status)
	}
	if ct := rec.Header().Get("Content-Type"); ct != "application/problem+json" {
		t.Errorf("content type = %q, want application/problem+json", ct)
	}
	var doc contracts.Problem
	decode(t, rec, &doc)
	if doc.Type != string(typ) {
		t.Errorf("problem type = %q, want %q", doc.Type, typ)
	}
}

const certificatePath = "/capabilities/https/certificate"

// TestHttpsInWorkerStatus asserts /status always carries the block: for an env without such a port,
// for a worker that waits, and with what tells the controller whether a held certificate is right.
func TestHttpsInWorkerStatus(t *testing.T) {
	held := contracts.HeldCertificate{
		Host:     "acme-widgets-a3efb1.envs.example.com",
		NotAfter: time.Date(2026, 6, 23, 18, 25, 10, 0, time.UTC),
		Root:     "3f9a1c2b",
	}
	for _, report := range []contracts.HttpsStatus{
		{State: contracts.HttpsStateDisabled},
		{State: contracts.HttpsStateAwaitingCertificate},
		{State: contracts.HttpsStateServing, Certificate: &held},
	} {
		t.Run(string(report.State), func(t *testing.T) {
			rec := do(t, httpsHandler(&internaltest.FakeHttps{Report: report}), "GET", "/status", authToken)
			if rec.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200", rec.Code)
			}
			var status contracts.WorkerStatus
			decode(t, rec, &status)
			if status.Https.State != report.State {
				t.Errorf("https state = %q, want %q", status.Https.State, report.State)
			}
			if report.Certificate == nil {
				if status.Https.Certificate != nil {
					t.Errorf("certificate = %+v, want none", status.Https.Certificate)
				}
			} else if status.Https.Certificate == nil || *status.Https.Certificate != held {
				t.Errorf("certificate = %+v, want %+v", status.Https.Certificate, held)
			}
		})
	}
}

func TestHttpsCertificateAccepted(t *testing.T) {
	fake := &internaltest.FakeHttps{IsEnabled: true}
	rec := put(t, httpsHandler(fake), certificatePath, authToken,
		`{"privateKey":"the key\n","certificateChain":"its own\nthe next\n"}`)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", rec.Code)
	}
	want := contracts.HttpsCertificate{PrivateKey: "the key\n", CertificateChain: "its own\nthe next\n"}
	if len(fake.Pushes) != 1 || fake.Pushes[0] != want {
		t.Errorf("pushes = %+v, want the body verbatim, once", fake.Pushes)
	}
}

// TestHttpsCertificateUnusable500 covers a body that does not decode and one the capability rejects:
// the previous certificate is still in place either way, and the controller tries again.
func TestHttpsCertificateUnusable500(t *testing.T) {
	for _, tc := range []struct {
		name string
		body string
		err  error
	}{
		{"undecodable body", `{"privateKey":`, nil},
		{"empty body", ``, nil},
		{"capability rejects it", `{"privateKey":"nope"}`, errors.New("the certificate and its key")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fake := &internaltest.FakeHttps{IsEnabled: true, CertificateErr: tc.err}
			rec := put(t, httpsHandler(fake), certificatePath, authToken, tc.body)
			assertProblem(t, rec, http.StatusInternalServerError, contracts.ProblemTypeInternal)
		})
	}
}

func TestHttpsCertificateWithoutSuchAPort409(t *testing.T) {
	fake := &internaltest.FakeHttps{}
	rec := put(t, httpsHandler(fake), certificatePath, authToken, `{}`)
	assertProblem(t, rec, http.StatusConflict, contracts.ProblemTypeCapabilityUnavailable)
	if len(fake.Pushes) != 0 {
		t.Errorf("the push reached a capability that is not composed: %+v", fake.Pushes)
	}
}

func TestHttpsCertificateRequiresTheBearer(t *testing.T) {
	fake := &internaltest.FakeHttps{IsEnabled: true}
	rec := put(t, httpsHandler(fake), certificatePath, "", `{}`)
	assertProblem(t, rec, http.StatusUnauthorized, contracts.ProblemTypeUnauthenticated)
	if len(fake.Pushes) != 0 {
		t.Errorf("an unauthenticated push reached the capability: %+v", fake.Pushes)
	}
}
