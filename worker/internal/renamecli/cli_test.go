package renamecli

import (
	"bytes"
	"errors"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// fakeClient is a scripted controllerclient.RenameClient: it returns a canned RenameResponse and
// records the env-id + name each Rename received (and whether it was called at all — the
// precondition test asserts it is NOT dialed).
type fakeClient struct {
	resp     controllerclient.RenameResponse
	calls    int
	gotEnvId string
	gotName  string
}

func (f *fakeClient) Rename(envId, name string) controllerclient.RenameResponse {
	f.calls++
	f.gotEnvId = envId
	f.gotName = name
	return f.resp
}

// fakeClock advances monotonic on each sleep instead of waiting, so the poll runs deterministically
// without ever sleeping (the analogue of sessioncli's fakeAttachClock). It records the sleep count
// so a test can assert no spurious wait on a no-op.
type fakeClock struct {
	now    float64
	sleeps int
}

func (c *fakeClock) monotonic() float64 { return c.now }
func (c *fakeClock) sleep(seconds float64) {
	c.sleeps++
	c.now += seconds
}

// scriptedRead returns a ReadEnvName seam that returns a queued sequence of (name, present) reads,
// repeating the LAST entry once exhausted (so a "never matches" script just keeps returning its
// final value). It records the call count via calls.
func scriptedRead(reads []readResult, calls *int) func(string) (string, bool, error) {
	return func(string) (string, bool, error) {
		*calls++
		i := *calls - 1
		if i >= len(reads) {
			i = len(reads) - 1
		}
		r := reads[i]
		return r.name, r.present, r.err
	}
}

type readResult struct {
	name    string
	present bool
	err     error
}

func deps(c controllerclient.RenameClient, clk *fakeClock, read func(string) (string, bool, error)) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	return Deps{
		EnvId:       "env-abc",
		Client:      c,
		Out:         &out,
		Err:         &errb,
		NewClock:    func() clock { return clk },
		ReadEnvName: read,
		EnvNamePath: "/run/kubecoder/env-name",
	}, &out, &errb
}

func ptr(s string) *string { return &s }

// TS-06-01: StatusOK Name="foo" and a read seam that returns "foo" on the first poll → exit 0, a
// success line, and the poll matches on the FIRST check (no sleep).
func TestRenameOKMatchesOnFirstRead(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.RenameResponse{Status: controllerclient.RenameStatusOK, Name: ptr("foo")}}
	clk := &fakeClock{}
	var reads int
	d, out, errb := deps(fc, clk, scriptedRead([]readResult{{name: "foo", present: true}}, &reads))

	if code := Rename(d, "foo"); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if fc.calls != 1 || fc.gotEnvId != "env-abc" || fc.gotName != "foo" {
		t.Errorf("client called %d times with (%q,%q), want 1 with (env-abc,foo)", fc.calls, fc.gotEnvId, fc.gotName)
	}
	if !strings.Contains(out.String(), "foo") {
		t.Errorf("success line missing the new name; got:\n%s", out.String())
	}
	if strings.Contains(out.String(), "propagation unobserved") {
		t.Errorf("must NOT print the timeout line on an immediate match; got:\n%s", out.String())
	}
	if clk.sleeps != 0 {
		t.Errorf("clock slept %d times, want 0 (matched on the first check)", clk.sleeps)
	}
	if errb.Len() != 0 {
		t.Errorf("Err should be empty on success; got: %s", errb.String())
	}
}

// TS-06-02: StatusOK Name="foo" and a read seam that is absent for the first few reads then "foo" →
// exit 0; the poll observes the absent→present transition and returns promptly (the fakeClock only
// advances to the match, never the full window).
func TestRenameOKAppearsThenMatches(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.RenameResponse{Status: controllerclient.RenameStatusOK, Name: ptr("foo")}}
	clk := &fakeClock{}
	var reads int
	script := []readResult{
		{present: false},
		{present: false},
		{name: "foo", present: true},
	}
	d, out, _ := deps(fc, clk, scriptedRead(script, &reads))

	if code := Rename(d, "foo"); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if strings.Contains(out.String(), "propagation unobserved") {
		t.Errorf("must NOT print the timeout line when the name appears mid-window; got:\n%s", out.String())
	}
	// It matched on the 3rd read, so it slept exactly twice (after the 1st and 2nd absent reads).
	if clk.sleeps != 2 {
		t.Errorf("clock slept %d times, want 2 (two absent reads before the match)", clk.sleeps)
	}
}

// TS-06-03: StatusOK Name="foo" and a read seam that NEVER returns "foo" → exit 0 with the distinct
// non-failing "renamed, propagation unobserved" line.
func TestRenameOKNeverMatchesTimesOutNonFailing(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.RenameResponse{Status: controllerclient.RenameStatusOK, Name: ptr("foo")}}
	clk := &fakeClock{}
	var reads int
	// Always absent — the poll exhausts the window and re-checks, still no match.
	d, out, errb := deps(fc, clk, scriptedRead([]readResult{{present: false}}, &reads))

	if code := Rename(d, "foo"); code != 0 {
		t.Fatalf("exit = %d, want 0 (a timeout is NON-failing)", code)
	}
	if !strings.Contains(out.String(), "propagation unobserved") {
		t.Errorf("timeout must print the 'renamed, propagation unobserved' line; got:\n%s", out.String())
	}
	if errb.Len() != 0 {
		t.Errorf("Err should be empty on a non-failing timeout; got: %s", errb.String())
	}
	// The window is 5s at 0.1s polls → it must have slept many times before timing out.
	if clk.sleeps == 0 {
		t.Error("a never-matching poll must have slept across the window, got 0 sleeps")
	}
}

// TS-06-04: StatusOK Name=nil (a clear) and a read seam reporting the file already absent → exit 0
// immediately (the present→absent watch matches on the first check, a no-op against an absent
// target).
func TestRenameOKClearTargetAbsentMatchesImmediately(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.RenameResponse{Status: controllerclient.RenameStatusOK, Name: nil}}
	clk := &fakeClock{}
	var reads int
	d, out, _ := deps(fc, clk, scriptedRead([]readResult{{present: false}}, &reads))

	if code := Rename(d, ""); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "cleared") {
		t.Errorf("a null-name success must report a clear; got:\n%s", out.String())
	}
	if strings.Contains(out.String(), "propagation unobserved") {
		t.Errorf("a clear against an already-absent file is an immediate match; got:\n%s", out.String())
	}
	if clk.sleeps != 0 {
		t.Errorf("clock slept %d times, want 0 (absent target already matches)", clk.sleeps)
	}
}

// TS-06-05: StatusOK Name="foo" and a read seam already returning "foo" (new == old no-op) → exit 0
// immediately with NO full-window wait (the no-op-returns-immediately behaviour).
func TestRenameOKNoOpReturnsImmediately(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.RenameResponse{Status: controllerclient.RenameStatusOK, Name: ptr("foo")}}
	clk := &fakeClock{}
	var reads int
	d, _, _ := deps(fc, clk, scriptedRead([]readResult{{name: "foo", present: true}}, &reads))

	if code := Rename(d, "foo"); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if clk.sleeps != 0 {
		t.Errorf("a no-op (file already matches) must not sleep at all, got %d sleeps", clk.sleeps)
	}
	if reads != 1 {
		t.Errorf("a no-op must read the file exactly once, got %d reads", reads)
	}
}

// TS-06-06: StatusRefused → exit 3 (NOT exit 1 — rename maps 422 to 3, both 422 and 409 land here),
// and NO poll runs (the read seam is never called). The refusal QUOTES the controller — which of the
// two it was is in the problem document, so the message no longer guesses "invalid, in use, or the
// env is being deleted" at a controller that had already told them apart (#478).
func TestRenameRefusedQuotesTheController(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.RenameResponse{
		Status: controllerclient.RenameStatusRefused,
		Problem: controllerclient.Problem{
			Document: true,
			Type:     "name-conflict",
			Title:    "another environment already uses that name",
			Detail:   "pick a name no other environment has",
		},
		HTTPStatus: 409,
	}}
	clk := &fakeClock{}
	var reads int
	d, out, errb := deps(fc, clk, scriptedRead([]readResult{{present: false}}, &reads))

	if code := Rename(d, "bad"); code != 3 {
		t.Fatalf("exit = %d, want 3 (refused; NOT 1)", code)
	}
	if got := errb.String(); got != "rename refused: another environment already uses that name\npick a name no other environment has\n" {
		t.Errorf("stderr = %q, want the controller's title and detail", got)
	}
	if out.Len() != 0 {
		t.Errorf("Out should be empty on a refusal; got: %s", out.String())
	}
	if reads != 0 {
		t.Errorf("no poll must run on a refusal, got %d reads", reads)
	}
}

// A refusal whose answer carried no problem document at all still says something: the status code is
// then the only thing there is to say, and the exit class is unmoved.
func TestRenameRefusedWithoutAProblemDocumentNamesTheStatus(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.RenameResponse{Status: controllerclient.RenameStatusRefused, HTTPStatus: 409}}
	clk := &fakeClock{}
	var reads int
	d, _, errb := deps(fc, clk, scriptedRead([]readResult{{present: false}}, &reads))

	if code := Rename(d, "bad"); code != 3 {
		t.Fatalf("exit = %d, want 3", code)
	}
	if !strings.Contains(errb.String(), "409") {
		t.Errorf("a document-less refusal must name the status; got:\n%s", errb.String())
	}
	if reads != 0 {
		t.Errorf("no poll must run on a refusal, got %d reads", reads)
	}
}

// A 503 that carried no problem document is the controller mid-roll: exit 5, the same code the
// transport failure it is a variant of returns, and no poll runs.
func TestRenameUnavailableExitsFive(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.RenameResponse{
		Status: controllerclient.RenameStatusUnavailable, HTTPStatus: 503,
	}}
	clk := &fakeClock{}
	var reads int
	d, _, errb := deps(fc, clk, scriptedRead([]readResult{{present: false}}, &reads))

	if code := Rename(d, "foo"); code != 5 {
		t.Fatalf("exit = %d, want 5", code)
	}
	if got := errb.String(); got != "controller unreachable: "+cliproblem.Unavailable+"\n" {
		t.Errorf("stderr = %q, want the unreachable line naming the bare 503", got)
	}
	if reads != 0 {
		t.Errorf("no poll must run when the controller is unreachable, got %d reads", reads)
	}
}

// TS-06-07: StatusForbidden → exit 4 with a clear stderr message; no poll runs.
func TestRenameForbiddenExitsFour(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.RenameResponse{Status: controllerclient.RenameStatusForbidden}}
	clk := &fakeClock{}
	var reads int
	d, _, errb := deps(fc, clk, scriptedRead([]readResult{{present: false}}, &reads))

	if code := Rename(d, "foo"); code != 4 {
		t.Fatalf("exit = %d, want 4", code)
	}
	if strings.TrimSpace(errb.String()) == "" {
		t.Error("forbidden must print a clear stderr message")
	}
	if reads != 0 {
		t.Errorf("no poll must run on forbidden, got %d reads", reads)
	}
}

// TS-06-08: StatusTransport → exit 5 with a controller-unreachable stderr message naming the cause;
// no poll runs.
func TestRenameTransportExitsFive(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.RenameResponse{
		Status: controllerclient.RenameStatusTransport,
		Err:    errors.New("dial tcp: connection refused"),
	}}
	clk := &fakeClock{}
	var reads int
	d, _, errb := deps(fc, clk, scriptedRead([]readResult{{present: false}}, &reads))

	if code := Rename(d, "foo"); code != 5 {
		t.Fatalf("exit = %d, want 5", code)
	}
	s := errb.String()
	if !strings.Contains(s, "unreachable") || !strings.Contains(s, "connection refused") {
		t.Errorf("transport message missing the cause; got:\n%s", s)
	}
	if reads != 0 {
		t.Errorf("no poll must run on transport failure, got %d reads", reads)
	}
}

// TS-06-09: StatusOther → exit 1 and no poll, with the controller's own words on stderr when it sent
// a problem document, the bare status when it did not, and the decode error when its 200 body could
// not be read.
func TestRenameOtherStatusExitsOne(t *testing.T) {
	cases := []struct {
		name string
		resp controllerclient.RenameResponse
		want string
	}{
		{"problem document", controllerclient.RenameResponse{
			Status:     controllerclient.RenameStatusOther,
			Problem:    controllerclient.Problem{Document: true, Type: "internal", Title: "the controller hit an unexpected error"},
			HTTPStatus: 500,
		}, "rename failed: the controller hit an unexpected error\n"},
		{"no problem document", controllerclient.RenameResponse{
			Status: controllerclient.RenameStatusOther, HTTPStatus: 500,
		}, "rename failed: the controller answered 500\n"},
		{"malformed 200", controllerclient.RenameResponse{
			Status: controllerclient.RenameStatusOther, HTTPStatus: 200,
			Err: errors.New("decode rename result: unexpected EOF"),
		}, "rename failed: the controller's answer could not be read: decode rename result: unexpected EOF\n"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fc := &fakeClient{resp: tc.resp}
			clk := &fakeClock{}
			var reads int
			d, _, errb := deps(fc, clk, scriptedRead([]readResult{{present: false}}, &reads))

			if code := Rename(d, "foo"); code != 1 {
				t.Fatalf("exit = %d, want 1", code)
			}
			if errb.String() != tc.want {
				t.Errorf("stderr = %q, want %q", errb.String(), tc.want)
			}
			if reads != 0 {
				t.Errorf("no poll must run on an other-status, got %d reads", reads)
			}
		})
	}
}

// TS-06-10: a Deps{LoadErr} with a nil Client → exit 1, the precondition message on Err, and the
// client is never dialed (a nil Client would panic if reached).
func TestRenamePreconditionLoadErr(t *testing.T) {
	var errb bytes.Buffer
	d := Deps{
		LoadErr: "env rename is not configured for this pod: KUBECODER_ENV_TOKEN unset (broken or outdated pod)",
		Err:     &errb,
	}

	if code := Rename(d, "foo"); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "KUBECODER_ENV_TOKEN") {
		t.Errorf("precondition message missing the missing var; got:\n%s", errb.String())
	}
	// Client is nil; reaching it would panic — that it does not proves the client was never dialed.
}

// TS-06-11: the request name passes through VERBATIM (no trim/clear in the CLI) and the pod's own
// env-id reaches the client.
func TestRenamePassesNameVerbatim(t *testing.T) {
	fc := &fakeClient{resp: controllerclient.RenameResponse{Status: controllerclient.RenameStatusOK, Name: ptr("  spacey  ")}}
	clk := &fakeClock{}
	var reads int
	d, _, _ := deps(fc, clk, scriptedRead([]readResult{{name: "  spacey  ", present: true}}, &reads))

	if code := Rename(d, "  spacey  "); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if fc.gotName != "  spacey  " {
		t.Errorf("client received name %q, want the verbatim arg \"  spacey  \" (no CLI trim)", fc.gotName)
	}
	if fc.gotEnvId != "env-abc" {
		t.Errorf("client received env-id %q, want the pod's own env-abc", fc.gotEnvId)
	}
}
