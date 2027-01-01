package controllerclient_test

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// timerDoc is a surface-① Timer as the controller serialises it, carrying one field the tolerant
// subset does not read (`futureField`), so the verbatim Raw is witnessed.
const timerDoc = `{"timerId":"3f9a1c2e","repo":"KubeCoderApp/KubeCoder","title":"Nightly triage",` +
	`"prompt":"Triage the inbox.\nThen report.","at":null,"cron":"0 3 * * *","timezone":"Europe/Amsterdam",` +
	`"model":null,"reasoningEffort":null,"createdAt":"2026-09-18T08:00:00Z","nextRunAt":"2026-09-20T01:00:00Z",` +
	`"lastScheduledFor":"2026-09-19T01:00:00Z","running":null,` +
	`"lastSuccess":{"scheduledFor":"2026-09-18T01:00:00Z","startedAt":"2026-09-18T01:00:02.5Z","endedAt":"2026-09-18T01:04:00Z","envId":"e","sessionName":"s","result":"ok"},` +
	`"lastFailure":{"scheduledFor":"2026-09-19T01:00:00Z","startedAt":"2026-09-19T01:00:01Z","endedAt":"2026-09-19T01:00:01Z","outcome":"skipped","reason":"in-use","envId":null,"sessionName":null,"result":null,"judged":[{"envId":"e","detail":"session claude is working"}]},` +
	`"failedRuns":null,"retryAt":null,"inError":false,"futureField":{"x":1}}`

func timerServer(t *testing.T, handle func(w http.ResponseWriter, r *http.Request)) *controllerclient.HTTPClient {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(handle))
	t.Cleanup(srv.Close)
	return controllerclient.New(srv.URL, testToken)
}

func assertBearer(t *testing.T, r *http.Request) {
	t.Helper()
	if got := r.Header.Get("Authorization"); got != "Bearer "+testToken {
		t.Errorf("Authorization = %q, want Bearer <self-action-token>", got)
	}
}

// The list is a GET on the env-scoped family with the self-action bearer — naming no repo — and each
// item decodes into the render subset while Raw keeps the controller's document byte for byte.
func TestListTimersShapingAndDecode(t *testing.T) {
	c := timerServer(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/environments/"+testEnvID+"/timers" {
			t.Errorf("request = %s %s, want GET /environments/<env>/timers", r.Method, r.URL.Path)
		}
		if r.URL.RawQuery != "" {
			t.Errorf("query = %q, want none (the env-scoped route names no repo)", r.URL.RawQuery)
		}
		assertBearer(t, r)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"items":[` + timerDoc + `]}`))
	})

	res := c.ListTimers(testEnvID)
	if res.Status != controllerclient.LifecycleOK {
		t.Fatalf("status = %v (err %v), want LifecycleOK", res.Status, res.Err)
	}
	if len(res.Timers) != 1 {
		t.Fatalf("timers = %d, want 1", len(res.Timers))
	}
	got := res.Timers[0]
	if got.TimerId != "3f9a1c2e" || got.Title != "Nightly triage" || got.Cron != "0 3 * * *" || got.Timezone != "Europe/Amsterdam" {
		t.Errorf("decoded %+v", got)
	}
	if got.At != nil {
		t.Errorf("at = %v, want nil for a cron timer", got.At)
	}
	if got.NextRunAt == nil || !got.NextRunAt.Equal(time.Date(2026, 9, 20, 1, 0, 0, 0, time.UTC)) {
		t.Errorf("nextRunAt = %v", got.NextRunAt)
	}
	if got.LastSuccess == nil || !got.LastSuccess.StartedAt.Equal(time.Date(2026, 9, 18, 1, 0, 2, 5e8, time.UTC)) {
		t.Errorf("lastSuccess = %+v", got.LastSuccess)
	}
	if f := got.LastFailure; f == nil || f.Outcome != "skipped" || f.Reason != "in-use" {
		t.Errorf("lastFailure = %+v", f)
	}
	if string(got.Raw) != timerDoc {
		t.Errorf("Raw is not the controller's document verbatim:\n%s", got.Raw)
	}
}

// A one-off's retry state decodes into the render subset: the pending retry's number and due time,
// and the error state. Where the controller sends null, null and false they decode to their zeros.
func TestListTimersDecodesAOneOffsRetryState(t *testing.T) {
	const pending = `{"timerId":"d16e","title":"Digest","at":"2026-09-19T07:00:00Z","cron":null,"timezone":"UTC",` +
		`"nextRunAt":"2026-09-19T08:00:05Z","lastSuccess":null,"lastFailure":null,` +
		`"failedRuns":1,"retryAt":"2026-09-19T08:00:05Z","inError":false}`
	const usedUp = `{"timerId":"5eeb","title":"Sweep","at":"2026-09-18T18:00:00Z","cron":null,"timezone":"UTC",` +
		`"nextRunAt":null,"lastSuccess":null,"lastFailure":null,"failedRuns":4,"retryAt":null,"inError":true}`
	c := timerServer(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"items":[` + pending + `,` + usedUp + `,` + timerDoc + `]}`))
	})

	res := c.ListTimers(testEnvID)
	if res.Status != controllerclient.LifecycleOK || len(res.Timers) != 3 {
		t.Fatalf("status = %v (err %v), timers = %d; want LifecycleOK and 3", res.Status, res.Err, len(res.Timers))
	}
	if got := res.Timers[0]; got.FailedRuns != 1 || got.InError ||
		got.RetryAt == nil || !got.RetryAt.Equal(time.Date(2026, 9, 19, 8, 0, 5, 0, time.UTC)) {
		t.Errorf("pending retry decoded failedRuns %d, retryAt %v, inError %v", got.FailedRuns, got.RetryAt, got.InError)
	}
	if got := res.Timers[1]; got.FailedRuns != 4 || got.RetryAt != nil || !got.InError {
		t.Errorf("error state decoded failedRuns %d, retryAt %v, inError %v", got.FailedRuns, got.RetryAt, got.InError)
	}
	if got := res.Timers[2]; got.FailedRuns != 0 || got.RetryAt != nil || got.InError {
		t.Errorf("a cron timer decoded failedRuns %d, retryAt %v, inError %v", got.FailedRuns, got.RetryAt, got.InError)
	}
}

// An empty list is a non-nil empty slice.
func TestListTimersEmpty(t *testing.T) {
	c := timerServer(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"items":[]}`))
	})
	res := c.ListTimers(testEnvID)
	if res.Status != controllerclient.LifecycleOK || res.Timers == nil || len(res.Timers) != 0 {
		t.Fatalf("got %+v, want OK with an empty list", res)
	}
}

// The create POSTs the env-scoped route with a JSON body naming no repo; an empty optional is off the
// wire rather than an empty string, and the prompt passes through verbatim, newlines included.
func TestCreateTimerShaping(t *testing.T) {
	c := timerServer(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/environments/"+testEnvID+"/timers" {
			t.Errorf("request = %s %s, want POST /environments/<env>/timers", r.Method, r.URL.Path)
		}
		assertBearer(t, r)
		if ct := r.Header.Get("Content-Type"); ct != "application/json" {
			t.Errorf("Content-Type = %q, want application/json", ct)
		}
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatalf("decode body: %v", err)
		}
		want := map[string]any{"title": "Nightly triage", "prompt": "line one\nline two\n", "cron": "0 3 * * *", "model": "opus"}
		if len(body) != len(want) {
			t.Errorf("body = %v, want exactly %v", body, want)
		}
		for k, v := range want {
			if body[k] != v {
				t.Errorf("body[%q] = %v, want %v", k, body[k], v)
			}
		}
		_, _ = w.Write([]byte(timerDoc))
	})

	res := c.CreateTimer(testEnvID, controllerclient.CreateTimerRequest{
		Title: "Nightly triage", Prompt: "line one\nline two\n", Cron: "0 3 * * *", Model: "opus",
	})
	if res.Status != controllerclient.LifecycleOK {
		t.Fatalf("status = %v (err %v), want LifecycleOK", res.Status, res.Err)
	}
	if res.Timer.TimerId != "3f9a1c2e" || string(res.Timer.Raw) != timerDoc {
		t.Errorf("created timer = %+v", res.Timer)
	}
}

// A one-off sends `at` verbatim — the controller, not kc, owns the offset rule — and no `cron`.
func TestCreateTimerOneOffSendsAtOnly(t *testing.T) {
	c := timerServer(t, func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		if got := string(raw); got != `{"title":"t","prompt":"p","at":"2026-09-20T09:00:00"}` {
			t.Errorf("body = %s", got)
		}
		_, _ = w.Write([]byte(timerDoc))
	})
	c.CreateTimer(testEnvID, controllerclient.CreateTimerRequest{Title: "t", Prompt: "p", At: "2026-09-20T09:00:00"})
}

// The delete is a DELETE on the timer's own path segment; the id is escaped so it can name nothing
// but one segment, and a 204 is success.
func TestDeleteTimerShaping(t *testing.T) {
	for _, tc := range []struct{ id, wantRawPath string }{
		{"3f9a1c2e", "/environments/" + testEnvID + "/timers/3f9a1c2e"},
		{"../restart", "/environments/" + testEnvID + "/timers/..%2Frestart"},
	} {
		t.Run(tc.id, func(t *testing.T) {
			c := timerServer(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodDelete {
					t.Errorf("method = %s, want DELETE", r.Method)
				}
				if got := r.URL.EscapedPath(); got != tc.wantRawPath {
					t.Errorf("path = %q, want %q", got, tc.wantRawPath)
				}
				assertBearer(t, r)
				w.WriteHeader(http.StatusNoContent)
			})
			if res := c.DeleteTimer(testEnvID, tc.id); res.Status != controllerclient.LifecycleOK {
				t.Fatalf("status = %v, want LifecycleOK", res.Status)
			}
		})
	}
}

// Every non-2xx classifies exactly as the lifecycle verbs classify it, the problem document decoded:
// a 422 and a 409 are refusals, a 403 forbidden, the unknown timer's 404 the other-status bucket.
func TestTimerFailuresShareTheLifecycleClassification(t *testing.T) {
	cases := []struct {
		status int
		want   controllerclient.LifecycleStatus
	}{
		{http.StatusUnprocessableEntity, controllerclient.LifecycleRefused},
		{http.StatusConflict, controllerclient.LifecycleRefused},
		{http.StatusForbidden, controllerclient.LifecycleForbidden},
		{http.StatusNotFound, controllerclient.LifecycleOther},
		{http.StatusInternalServerError, controllerclient.LifecycleOther},
	}
	for _, tc := range cases {
		c := timerServer(t, func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(tc.status)
			_, _ = w.Write([]byte(`{"type":"x","status":0,"title":"the title","detail":"the detail"}`))
		})
		for name, res := range map[string]controllerclient.LifecycleResponse{
			"list":   c.ListTimers(testEnvID).LifecycleResponse,
			"create": c.CreateTimer(testEnvID, controllerclient.CreateTimerRequest{Title: "t", Prompt: "p", Cron: "* * * * *"}).LifecycleResponse,
			"delete": c.DeleteTimer(testEnvID, "x"),
		} {
			if res.Status != tc.want || res.HTTPStatus != tc.status {
				t.Errorf("%s %d: (%v, %d), want (%v, %d)", name, tc.status, res.Status, res.HTTPStatus, tc.want, tc.status)
			}
			if res.Problem.Title != "the title" || res.Problem.Detail != "the detail" {
				t.Errorf("%s %d: problem = %+v, want the document decoded", name, tc.status, res.Problem)
			}
		}
	}
}

// A 2xx whose body does not decode is explained by the decode error, in the other-status class.
func TestTimerMalformedSuccessIsOtherWithTheDecodeError(t *testing.T) {
	c := timerServer(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"items":[{"timerId":7}]}`))
	})
	res := c.ListTimers(testEnvID)
	if res.Status != controllerclient.LifecycleOther || res.Err == nil || !strings.Contains(res.Err.Error(), "decode timers") {
		t.Fatalf("got (%v, %v), want LifecycleOther with the decode error", res.Status, res.Err)
	}
	if res.Timers != nil {
		t.Errorf("timers = %v, want none from an unreadable answer", res.Timers)
	}
}

// No answer at all is a transport failure.
func TestTimerTransportFailure(t *testing.T) {
	srv := httptest.NewServer(http.NotFoundHandler())
	url := srv.URL
	srv.Close()

	c := controllerclient.New(url, testToken)
	if res := c.ListTimers(testEnvID); res.Status != controllerclient.LifecycleTransport || res.Err == nil {
		t.Errorf("list = (%v, %v), want LifecycleTransport with the error", res.Status, res.Err)
	}
	if res := c.DeleteTimer(testEnvID, "x"); res.Status != controllerclient.LifecycleTransport {
		t.Errorf("delete = %v, want LifecycleTransport", res.Status)
	}
}
