package server_test

import (
	"bytes"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
)

// sshdOpts is the default options with the sshd capability composed.
func sshdOpts() internaltest.SettingsOpts {
	opts := defaultOpts()
	opts.Sshd = true
	return opts
}

// sshdRuntime builds a ready runtime whose sshd capability is the given fake.
func sshdRuntime(t *testing.T, opts internaltest.SettingsOpts, fake *internaltest.FakeSshd) *runtime.Runtime {
	t.Helper()
	rt := readyRuntime(opts)
	rt.Sshd = fake
	return rt
}

// put drives a PUT with a JSON body and a bearer token.
func put(t *testing.T, h http.Handler, path, token, body string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(http.MethodPut, path, bytes.NewBufferString(body))
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func TestSshdStatusRoute(t *testing.T) {
	notAfter := time.Date(2026, 6, 23, 18, 25, 10, 0, time.UTC)
	url := "vscode://vscode-remote/ssh-remote+ubuntu@ns-proj-abc123.home/work/proj?windowId=_blank"
	fake := &internaltest.FakeSshd{IsEnabled: true, Report: contracts.SshdStatus{
		State:               contracts.SshdStateRunning,
		Url:                 &url,
		CertificateNotAfter: &notAfter,
	}}
	h := server.New(sshdRuntime(t, sshdOpts(), fake))

	rec := do(t, h, "GET", "/capabilities/sshd", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var got contracts.SshdStatus
	decode(t, rec, &got)
	if got.State != contracts.SshdStateRunning {
		t.Errorf("state = %q, want running", got.State)
	}
	if got.Url == nil || *got.Url != url {
		t.Errorf("url = %v, want %q", got.Url, url)
	}
	if got.CertificateNotAfter == nil || !got.CertificateNotAfter.Equal(notAfter) {
		t.Errorf("certificateNotAfter = %v, want %v", got.CertificateNotAfter, notAfter)
	}
}

// TestSshdInWorkerStatus asserts /status carries the sshd block — it is required and always present,
// even for an env that composes no sshd.
func TestSshdInWorkerStatus(t *testing.T) {
	for _, tc := range []struct {
		name    string
		enabled bool
		state   contracts.SshdState
	}{
		{"composed", true, contracts.SshdStateAwaitingIdentity},
		{"not composed", false, contracts.SshdStateDisabled},
	} {
		t.Run(tc.name, func(t *testing.T) {
			opts := defaultOpts()
			opts.Sshd = tc.enabled
			fake := &internaltest.FakeSshd{IsEnabled: tc.enabled, Report: contracts.SshdStatus{State: tc.state}}
			h := server.New(sshdRuntime(t, opts, fake))

			rec := do(t, h, "GET", "/status", authToken)
			if rec.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200", rec.Code)
			}
			var status contracts.WorkerStatus
			decode(t, rec, &status)
			if status.Sshd.State != tc.state {
				t.Errorf("sshd state = %q, want %q", status.Sshd.State, tc.state)
			}
		})
	}
}

func TestSshdHostIdentityAccepted(t *testing.T) {
	fake := &internaltest.FakeSshd{IsEnabled: true}
	h := server.New(sshdRuntime(t, sshdOpts(), fake))

	body := `{"privateKey":"-----BEGIN OPENSSH PRIVATE KEY-----\nkey\n","certificate":"ssh-ed25519-cert-v01@openssh.com AAAA host\n"}`
	rec := put(t, h, "/capabilities/sshd/host-identity", authToken, body)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", rec.Code)
	}
	if len(fake.Identities) != 1 {
		t.Fatalf("pushes recorded = %d, want 1", len(fake.Identities))
	}
	got := fake.Identities[0]
	if got.PrivateKey != "-----BEGIN OPENSSH PRIVATE KEY-----\nkey\n" {
		t.Errorf("privateKey = %q, want the pushed key verbatim", got.PrivateKey)
	}
	if got.Certificate == nil || *got.Certificate != "ssh-ed25519-cert-v01@openssh.com AAAA host\n" {
		t.Errorf("certificate = %v, want the pushed certificate verbatim", got.Certificate)
	}
}

// TestSshdHostIdentityWithoutCertificate covers the CA-outage push: the bare key, `certificate` null.
func TestSshdHostIdentityWithoutCertificate(t *testing.T) {
	fake := &internaltest.FakeSshd{IsEnabled: true}
	h := server.New(sshdRuntime(t, sshdOpts(), fake))

	rec := put(t, h, "/capabilities/sshd/host-identity", authToken,
		`{"privateKey":"-----BEGIN OPENSSH PRIVATE KEY-----\nkey\n","certificate":null}`)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", rec.Code)
	}
	if len(fake.Identities) != 1 || fake.Identities[0].Certificate != nil {
		t.Errorf("recorded identity = %+v, want one push with no certificate", fake.Identities)
	}
}

// TestSshdHostIdentityUnusable500 covers both halves of the all-or-nothing rule: a body that does
// not decode, and one the capability rejects. Neither is a 4xx — the previous identity is still in
// place and the controller retries.
func TestSshdHostIdentityUnusable500(t *testing.T) {
	errUnusable := errors.New("host private key does not parse")
	for _, tc := range []struct {
		name string
		body string
		err  error
	}{
		{"undecodable body", `{"privateKey":`, nil},
		{"empty body", ``, nil},
		{"capability rejects it", `{"privateKey":"nope"}`, errUnusable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fake := &internaltest.FakeSshd{IsEnabled: true, IdentityErr: tc.err}
			h := server.New(sshdRuntime(t, sshdOpts(), fake))

			rec := put(t, h, "/capabilities/sshd/host-identity", authToken, tc.body)
			if rec.Code != http.StatusInternalServerError {
				t.Fatalf("status = %d, want 500", rec.Code)
			}
			if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
				t.Errorf("content-type = %q, want problem+json", ct)
			}
			var prob contracts.Problem
			decode(t, rec, &prob)
			if prob.Type != "internal" {
				t.Errorf("problem type = %q, want internal", prob.Type)
			}
		})
	}
}

func TestSshdDisabled409(t *testing.T) {
	opts := defaultOpts()
	opts.Sshd = false
	h := server.New(sshdRuntime(t, opts, &internaltest.FakeSshd{IsEnabled: false}))

	for _, tc := range []struct{ method, path string }{
		{"GET", "/capabilities/sshd"},
		{"PUT", "/capabilities/sshd/host-identity"},
	} {
		rec := do(t, h, tc.method, tc.path, authToken)
		if rec.Code != http.StatusConflict {
			t.Errorf("%s %s status = %d, want 409", tc.method, tc.path, rec.Code)
			continue
		}
		var prob contracts.Problem
		decode(t, rec, &prob)
		if prob.Type != "capability-unavailable" {
			t.Errorf("%s %s problem type = %q, want capability-unavailable", tc.method, tc.path, prob.Type)
		}
	}
}

// TestSshdRoutesRequireTheBearer proves both routes carry the per-route wrap — an unwrapped
// surface-③ route is unauthenticated.
func TestSshdRoutesRequireTheBearer(t *testing.T) {
	fake := &internaltest.FakeSshd{IsEnabled: true}
	h := server.New(sshdRuntime(t, sshdOpts(), fake))

	for _, tc := range []struct{ method, path string }{
		{"GET", "/capabilities/sshd"},
		{"PUT", "/capabilities/sshd/host-identity"},
	} {
		rec := do(t, h, tc.method, tc.path, "")
		if rec.Code != http.StatusUnauthorized {
			t.Errorf("%s %s status = %d, want 401 without a token", tc.method, tc.path, rec.Code)
		}
	}
	if len(fake.Identities) != 0 {
		t.Errorf("an unauthenticated push reached the capability: %+v", fake.Identities)
	}
}
