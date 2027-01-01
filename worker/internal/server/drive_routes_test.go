package server_test

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/headless"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/notify"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// readyDrive builds a ready surface-③ runtime whose Drive is the given scripted FakeDrive.
func readyDrive(fd *internaltest.FakeDrive) *runtime.Runtime {
	rt := internaltest.MakeRuntimeWith(defaultOpts(), &internaltest.FakeSessions{})
	rt.Drive = fd
	return readyWith(rt)
}

// localDrive builds the UNAUTHENTICATED localhost handler whose Drive is the given FakeDrive.
func localDrive(fd *internaltest.FakeDrive) http.Handler {
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{}, &internaltest.FakeSessions{})
	rt.Drive = fd
	return server.NewLocal(rt)
}

// --- create-headless ---------------------------------------------------------

// A create with --agent/--model/--reasoning-effort forwards them all first-class (CT-14) and returns
// the 200 status snapshot.
func TestCreateHeadless(t *testing.T) {
	fd := &internaltest.FakeDrive{CreateSnap: contracts.StatusSnapshot{Name: "claude", Mode: contracts.SessionModeHeadless, Title: "claude"}}
	h := server.New(readyDrive(fd))
	rec := doBodyToken(t, h, "POST", "/sessions/headless", authToken,
		`{"cwd":"/work/proj","resume":"sess-1","agent":"backend","model":"opus","reasoningEffort":"high"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var snap contracts.StatusSnapshot
	decode(t, rec, &snap)
	if snap.Name != "claude" || snap.Mode != contracts.SessionModeHeadless || snap.Title != "claude" {
		t.Errorf("snap = %+v, want claude/headless with its title", snap)
	}
	if len(fd.CreateReqs) != 1 {
		t.Fatalf("Create calls = %d, want 1", len(fd.CreateReqs))
	}
	req := fd.CreateReqs[0]
	if req.Agent == nil || *req.Agent != "backend" || req.Model == nil || *req.Model != "opus" ||
		req.ReasoningEffort == nil || *req.ReasoningEffort != "high" || req.Resume == nil || *req.Resume != "sess-1" {
		t.Errorf("Create req = %+v, want agent/model/reasoningEffort/resume forwarded", req)
	}
}

// A create whose env carries a NAME under the reserved KUBECODER_ prefix is refused 400
// validation-error on BOTH front doors — the token-wrapped ③ route and the unauthenticated localhost
// one — and never reaches the Drive; an unreserved NAME (incl. one merely containing the prefix)
// passes through.
func TestCreateHeadlessReservedEnv(t *testing.T) {
	doors := []struct {
		name string
		post func(fd *internaltest.FakeDrive, body string) *httptest.ResponseRecorder
	}{
		{"surface3", func(fd *internaltest.FakeDrive, body string) *httptest.ResponseRecorder {
			return doBodyToken(t, server.New(readyDrive(fd)), "POST", "/sessions/headless", authToken, body)
		}},
		{"local", func(fd *internaltest.FakeDrive, body string) *httptest.ResponseRecorder {
			return doBody(t, localDrive(fd), "POST", "/local/sessions/headless", body)
		}},
	}
	cases := []struct {
		name    string
		env     string
		refused bool
	}{
		{"session name", `["KUBECODER_SESSION_NAME=x"]`, true},
		{"bare prefix", `["KUBECODER_=x"]`, true},
		{"after an allowed one", `["TZ=UTC","KUBECODER_ENV_TOKEN=x"]`, true},
		{"no value", `["KUBECODER_X"]`, true},
		{"unreserved", `["TZ=UTC","MY_KUBECODER_X=1"]`, false},
		{"lowercase", `["kubecoder_x=1"]`, false},
	}
	for _, door := range doors {
		for _, tc := range cases {
			t.Run(door.name+"/"+tc.name, func(t *testing.T) {
				fd := &internaltest.FakeDrive{CreateSnap: contracts.StatusSnapshot{Name: "claude", Mode: contracts.SessionModeHeadless}}
				rec := door.post(fd, `{"env":`+tc.env+`}`)
				if !tc.refused {
					if rec.Code != http.StatusOK || len(fd.CreateReqs) != 1 {
						t.Fatalf("status = %d, Create calls = %d; want 200 and 1", rec.Code, len(fd.CreateReqs))
					}
					return
				}
				if rec.Code != http.StatusBadRequest {
					t.Fatalf("status = %d, want 400", rec.Code)
				}
				var p contracts.Problem
				decode(t, rec, &p)
				if p.Type != string(contracts.ProblemTypeValidationError) ||
					!strings.Contains(p.Title, "NAME must not begin with KUBECODER_") {
					t.Errorf("problem = %+v, want validation-error naming the reserved prefix", p)
				}
				if len(fd.CreateReqs) != 0 {
					t.Errorf("Create calls = %d, want 0", len(fd.CreateReqs))
				}
			})
		}
	}
}

// A create the engine refuses reaches the caller with its cause on both front doors: a pod without
// the sandbox profile is 409 capability-unavailable, a scope the engine cannot hold 400
// validation-error, each titled with the engine's own text; any other create failure stays 500
// internal.
func TestCreateHeadlessRefusals(t *testing.T) {
	doors := []struct {
		name string
		post func(fd *internaltest.FakeDrive) *httptest.ResponseRecorder
	}{
		{"surface3", func(fd *internaltest.FakeDrive) *httptest.ResponseRecorder {
			return doBodyToken(t, server.New(readyDrive(fd)), "POST", "/sessions/headless", authToken, `{"sandbox":true}`)
		}},
		{"local", func(fd *internaltest.FakeDrive) *httptest.ResponseRecorder {
			return doBody(t, localDrive(fd), "POST", "/local/sessions/headless", `{"sandbox":true}`)
		}},
	}
	invalid := fmt.Errorf("%w: sandboxWritableDirs entry %q does not exist", headless.ErrInvalidScope, "/work/gone")
	cases := []struct {
		name   string
		err    error
		status int
		typ    contracts.ProblemType
		title  string
	}{
		{"no profile", headless.ErrSandboxUnavailable, http.StatusConflict, contracts.ProblemTypeCapabilityUnavailable,
			"sandboxing is not enabled for this environment: its pod was composed without controllerConfig.sandboxAppArmorProfile; restart the environment once that key is set"},
		{"invalid scope", invalid, http.StatusBadRequest, contracts.ProblemTypeValidationError,
			`invalid sandbox scope: sandboxWritableDirs entry "/work/gone" does not exist`},
		{"anything else", errors.New("disk full"), http.StatusInternalServerError, contracts.ProblemTypeInternal,
			"failed to create headless session"},
	}
	for _, door := range doors {
		for _, tc := range cases {
			t.Run(door.name+"/"+tc.name, func(t *testing.T) {
				rec := door.post(&internaltest.FakeDrive{CreateErr: tc.err})
				if rec.Code != tc.status {
					t.Fatalf("status = %d, want %d", rec.Code, tc.status)
				}
				var p contracts.Problem
				decode(t, rec, &p)
				if p.Type != string(tc.typ) || p.Title != tc.title || p.Status != tc.status {
					t.Errorf("problem = %+v, want %s %q", p, tc.typ, tc.title)
				}
			})
		}
	}
}

// --- send --------------------------------------------------------------------

// A send returns 202 with NO body and delivers the message to the engine.
func TestSendHeadless202NoBody(t *testing.T) {
	fd := &internaltest.FakeDrive{}
	h := server.New(readyDrive(fd))
	rec := doBodyToken(t, h, "POST", "/sessions/headless/claude/messages", authToken, `{"message":"do the thing"}`)
	if rec.Code != http.StatusAccepted {
		t.Fatalf("status = %d, want 202", rec.Code)
	}
	if rec.Body.Len() != 0 {
		t.Errorf("body = %q, want empty (202 no body)", rec.Body.String())
	}
	if len(fd.SendCalls) != 1 || fd.SendCalls[0] != (internaltest.DriveSend{Name: "claude", Message: "do the thing"}) {
		t.Errorf("Send calls = %+v, want [{claude, do the thing, the plain send}]", fd.SendCalls)
	}
}

// A send to a busy session → 409 with the DEDICATED session-busy problem type (not
// capability-unavailable), so the controller can pass "busy, re-poll" through distinctly.
func TestSendHeadlessBusy409(t *testing.T) {
	fd := &internaltest.FakeDrive{SendErr: headless.ErrBusy}
	h := server.New(readyDrive(fd))
	rec := doBodyToken(t, h, "POST", "/sessions/headless/claude/messages", authToken, `{"message":"x"}`)
	if rec.Code != http.StatusConflict {
		t.Fatalf("status = %d, want 409", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
		t.Errorf("content-type = %q, want problem+json", ct)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != string(contracts.ProblemTypeSessionBusy) {
		t.Errorf("problem type = %q, want session-busy", prob.Type)
	}
}

// Both doors pass the send's midTurn opt-in on to the drive; an absent one is the plain send.
func TestSendHeadlessForwardsTheMidTurnOptIn(t *testing.T) {
	for _, tc := range []struct {
		name    string
		body    string
		midTurn bool
	}{
		{"opted in", `{"message":"also this","midTurn":true}`, true},
		{"plain", `{"message":"also this","midTurn":false}`, false},
		{"absent", `{"message":"also this"}`, false},
	} {
		for _, door := range []struct {
			name string
			send func(fd *internaltest.FakeDrive) *httptest.ResponseRecorder
		}{
			{"surface 3", func(fd *internaltest.FakeDrive) *httptest.ResponseRecorder {
				return doBodyToken(t, server.New(readyDrive(fd)), "POST", "/sessions/headless/claude/messages", authToken, tc.body)
			}},
			{"localhost", func(fd *internaltest.FakeDrive) *httptest.ResponseRecorder {
				return doBody(t, localDrive(fd), "POST", "/local/sessions/headless/claude/messages", tc.body)
			}},
		} {
			t.Run(tc.name+"/"+door.name, func(t *testing.T) {
				fd := &internaltest.FakeDrive{}
				if rec := door.send(fd); rec.Code != http.StatusAccepted {
					t.Fatalf("status = %d, want 202", rec.Code)
				}
				want := internaltest.DriveSend{Name: "claude", Message: "also this", MidTurn: tc.midTurn}
				if len(fd.SendCalls) != 1 || fd.SendCalls[0] != want {
					t.Errorf("Send calls = %+v, want [%+v]", fd.SendCalls, want)
				}
			})
		}
	}
}

// A send to an unknown/non-headless name → 404 not-found.
func TestSendHeadlessUnknown404(t *testing.T) {
	fd := &internaltest.FakeDrive{SendErr: headless.ErrUnknownSession}
	h := server.New(readyDrive(fd))
	rec := doBodyToken(t, h, "POST", "/sessions/headless/nope/messages", authToken, `{"message":"x"}`)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != "not-found" {
		t.Errorf("problem type = %q, want not-found", prob.Type)
	}
}

// --- log ---------------------------------------------------------------------

// A get_log forwards head/tail and returns the 200 condensed-line response.
func TestLogHeadless(t *testing.T) {
	fd := &internaltest.FakeDrive{LogResp: contracts.SessionLogResponse{Lines: []string{"[init] a", "[result] b"}}}
	h := server.New(readyDrive(fd))
	rec := do(t, h, "GET", "/sessions/headless/claude/log?head=2&tail=5", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp contracts.SessionLogResponse
	decode(t, rec, &resp)
	if len(resp.Lines) != 2 {
		t.Errorf("lines = %d, want 2", len(resp.Lines))
	}
	if fd.LogHead != 2 || fd.LogTail != 5 {
		t.Errorf("head/tail forwarded = %d/%d, want 2/5", fd.LogHead, fd.LogTail)
	}
}

func TestLogHeadlessUnknown404(t *testing.T) {
	fd := &internaltest.FakeDrive{LogErr: headless.ErrUnknownSession}
	h := server.New(readyDrive(fd))
	rec := do(t, h, "GET", "/sessions/headless/nope/log", authToken)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
}

// --- interrupt ---------------------------------------------------------------

func TestInterrupt204(t *testing.T) {
	fd := &internaltest.FakeDrive{}
	h := server.New(readyDrive(fd))
	rec := do(t, h, "POST", "/sessions/headless/claude/interrupt", authToken)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", rec.Code)
	}
	if rec.Body.Len() != 0 {
		t.Errorf("body = %q, want empty", rec.Body.String())
	}
	if len(fd.InterruptCalls) != 1 || fd.InterruptCalls[0] != "claude" {
		t.Errorf("interrupt calls = %v, want [claude]", fd.InterruptCalls)
	}
}

func TestInterruptUnknown404(t *testing.T) {
	fd := &internaltest.FakeDrive{InterruptErr: headless.ErrUnknownSession}
	h := server.New(readyDrive(fd))
	rec := do(t, h, "POST", "/sessions/headless/nope/interrupt", authToken)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
}

// --- unified status ----------------------------------------------------------

func TestUnifiedStatus(t *testing.T) {
	turn := 3
	st := contracts.HeadlessStatusBusy
	fd := &internaltest.FakeDrive{StatusSnap: contracts.StatusSnapshot{
		Name: "claude", Mode: contracts.SessionModeHeadless, Status: &st, Turn: &turn, Title: "review the diff",
	}}
	h := server.New(readyDrive(fd))
	rec := do(t, h, "GET", "/sessions/claude", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var snap contracts.StatusSnapshot
	decode(t, rec, &snap)
	if snap.Name != "claude" || snap.Mode != contracts.SessionModeHeadless || snap.Status == nil || *snap.Status != contracts.HeadlessStatusBusy {
		t.Errorf("snap = %+v, want claude/headless/busy", snap)
	}
	if snap.Title != "review the diff" {
		t.Errorf("snap title = %q, want it forwarded verbatim on the unified status", snap.Title)
	}
	if fd.StatusName != "claude" {
		t.Errorf("Status name = %q, want claude", fd.StatusName)
	}
}

// The wake-on-idle waitMs is clamped to the 10 s ceiling (a larger value must not long-poll past the
// controller's shared 15 s client into a spurious 502).
func TestUnifiedStatusWaitMsClamped(t *testing.T) {
	fd := &internaltest.FakeDrive{}
	h := server.New(readyDrive(fd))
	if rec := do(t, h, "GET", "/sessions/claude?waitMs=99999", authToken); rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if fd.StatusWaitMs == nil || *fd.StatusWaitMs != 10000 {
		t.Errorf("clamped waitMs = %v, want 10000", fd.StatusWaitMs)
	}
	// A small waitMs passes through unclamped.
	fd2 := &internaltest.FakeDrive{}
	h2 := server.New(readyDrive(fd2))
	do(t, h2, "GET", "/sessions/claude?waitMs=500", authToken)
	if fd2.StatusWaitMs == nil || *fd2.StatusWaitMs != 500 {
		t.Errorf("small waitMs = %v, want 500 (unclamped)", fd2.StatusWaitMs)
	}
}

// An unknown name → 404, whether the engine or the manager reported it unknown.
func TestUnifiedStatusUnknown404(t *testing.T) {
	for _, err := range []error{headless.ErrUnknownSession, session.ErrUnknownSession} {
		fd := &internaltest.FakeDrive{StatusErr: err}
		h := server.New(readyDrive(fd))
		rec := do(t, h, "GET", "/sessions/nope", authToken)
		if rec.Code != http.StatusNotFound {
			t.Fatalf("err %v: status = %d, want 404", err, rec.Code)
		}
	}
}

// --- unified end + list ------------------------------------------------------

func TestUnifiedDelete204(t *testing.T) {
	fd := &internaltest.FakeDrive{}
	h := server.New(readyDrive(fd))
	rec := do(t, h, "DELETE", "/sessions/claude", authToken)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", rec.Code)
	}
	if len(fd.EndCalls) != 1 || fd.EndCalls[0] != "claude" {
		t.Errorf("End calls = %v, want [claude]", fd.EndCalls)
	}
	// An unknown name is still a 204 no-op (idempotent).
	if rec := do(t, h, "DELETE", "/sessions/ghost", authToken); rec.Code != http.StatusNoContent {
		t.Errorf("DELETE unknown = %d, want 204 (idempotent)", rec.Code)
	}
}

func TestUnifiedListBothKinds(t *testing.T) {
	fd := &internaltest.FakeDrive{ListResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "claude", Mode: contracts.SessionModeInteractive, State: contracts.SessionStateRunning},
		{Name: "claude-2", Mode: contracts.SessionModeHeadless, State: contracts.SessionStateRunning},
	}}}
	h := server.New(readyDrive(fd))
	rec := do(t, h, "GET", "/sessions", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var list contracts.SessionListResponse
	decode(t, rec, &list)
	if len(list.Sessions) != 2 || list.Sessions[0].Mode != contracts.SessionModeInteractive || list.Sessions[1].Mode != contracts.SessionModeHeadless {
		t.Errorf("list = %+v, want interactive + headless with mode", list.Sessions)
	}
}

// --- auth --------------------------------------------------------------------

// Every ③ drive route rejects a missing bearer token with 401 (parity with the rest of surface ③).
func TestDriveRoutesRequireToken(t *testing.T) {
	fd := &internaltest.FakeDrive{}
	h := server.New(readyDrive(fd))
	for _, tc := range []struct{ method, path string }{
		{"POST", "/sessions/headless"},
		{"POST", "/sessions/headless/claude/messages"},
		{"GET", "/sessions/headless/claude/response"},
		{"GET", "/sessions/headless/claude/log"},
		{"POST", "/sessions/headless/claude/interrupt"},
		{"GET", "/sessions/claude"},
		{"DELETE", "/sessions/claude"},
	} {
		rec := do(t, h, tc.method, tc.path, "") // no token
		if rec.Code != http.StatusUnauthorized {
			t.Errorf("%s %s = %d, want 401", tc.method, tc.path, rec.Code)
		}
	}
}

// --- SSE response stream ------------------------------------------------------

// The response stream frames unconditional `event: log`(LogEvent) frames then a terminal
// `event: result`(ResultEvent), each data: payload the marshaled Task-01 contract model.
func TestResponseSSEFramesLogsThenResult(t *testing.T) {
	fd := &internaltest.FakeDrive{StreamEvents: []runtime.StreamEvent{
		{Kind: runtime.StreamEventLog, Log: contracts.LogEvent{Line: "[init] started", Offset: 15}},
		{Kind: runtime.StreamEventLog, Log: contracts.LogEvent{Line: "[result] done", Offset: 30}},
		{Kind: runtime.StreamEventResult, Result: contracts.ResultEvent{Turn: 1}},
	}}
	h := server.New(readyDrive(fd))
	rec := do(t, h, "GET", "/sessions/headless/claude/response", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); ct != "text/event-stream" {
		t.Errorf("content-type = %q, want text/event-stream", ct)
	}
	body := rec.Body.String()
	if n := strings.Count(body, "event: log\ndata: "); n != 2 {
		t.Errorf("log frames = %d, want 2 (body=%q)", n, body)
	}
	if !strings.Contains(body, "event: result\ndata: ") {
		t.Errorf("missing terminal result frame (body=%q)", body)
	}
	if !strings.Contains(body, `"line":"[init] started"`) || !strings.Contains(body, `"offset":15`) {
		t.Errorf("log data payload not the marshaled LogEvent (body=%q)", body)
	}
}

// A message frame is `event: message`(MessageEvent), its final flag on the wire even when false.
func TestResponseSSEFramesMessage(t *testing.T) {
	fd := &internaltest.FakeDrive{StreamEvents: []runtime.StreamEvent{
		{Kind: runtime.StreamEventLog, Log: contracts.LogEvent{Line: "[text] Let me look.", Offset: 20}},
		{Kind: runtime.StreamEventMessage, Message: contracts.MessageEvent{Text: "Let me look.\nThen fix it.", Final: false, Turn: 2, Offset: 90}},
		{Kind: runtime.StreamEventResult, Result: contracts.ResultEvent{Turn: 2}},
	}}
	rec := do(t, server.New(readyDrive(fd)), "GET", "/sessions/headless/claude/response", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	want := "event: message\ndata: " + `{"final":false,"offset":90,"text":"Let me look.\nThen fix it.","turn":2}` + "\n\n"
	if body := rec.Body.String(); !strings.Contains(body, want) {
		t.Errorf("body = %q, want the message frame %q", body, want)
	}
}

// A bounded waitMs ends the stream with a non-terminal `event: incomplete`(status) frame; waitMs +
// offset are forwarded to the engine (offset drives the reconnect replay).
func TestResponseSSEIncompleteAndParamsForwarded(t *testing.T) {
	st := contracts.HeadlessStatusBusy
	fd := &internaltest.FakeDrive{StreamEvents: []runtime.StreamEvent{
		{Kind: runtime.StreamEventIncomplete, Status: st},
	}}
	h := server.New(readyDrive(fd))
	rec := do(t, h, "GET", "/sessions/headless/claude/response?waitMs=250&offset=42", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), "event: incomplete\ndata: ") {
		t.Errorf("missing incomplete frame (body=%q)", rec.Body.String())
	}
	if fd.StreamOffset != 42 {
		t.Errorf("forwarded offset = %d, want 42", fd.StreamOffset)
	}
	if fd.StreamWaitMs == nil || *fd.StreamWaitMs != 250 {
		t.Errorf("forwarded waitMs = %v, want 250 (uncapped for the dedicated stream)", fd.StreamWaitMs)
	}
}

// An unknown/non-headless name errors from StreamResponse BEFORE any header, so it is a clean 404
// problem+json with NO SSE body.
func TestResponseSSEUnknown404(t *testing.T) {
	fd := &internaltest.FakeDrive{StreamErr: headless.ErrUnknownSession}
	h := server.New(readyDrive(fd))
	rec := do(t, h, "GET", "/sessions/headless/nope/response", authToken)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
		t.Errorf("content-type = %q, want problem+json (no SSE body)", ct)
	}
}

// nonFlusher wraps a ResponseWriter but hides its Flush method, so the handler's http.Flusher
// assertion fails.
type nonFlusher struct{ http.ResponseWriter }

// A non-flushing writer → 500 streaming unsupported (the flusher check fires before any stream).
func TestResponseSSENonFlushing500(t *testing.T) {
	fd := &internaltest.FakeDrive{}
	h := server.New(readyDrive(fd))
	req := httptest.NewRequest("GET", "/sessions/headless/claude/response", nil)
	req.Header.Set("Authorization", "Bearer "+authToken)
	rec := httptest.NewRecorder()
	h.ServeHTTP(nonFlusher{rec}, req)
	if rec.Code != http.StatusInternalServerError {
		t.Fatalf("status = %d, want 500", rec.Code)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != "internal" {
		t.Errorf("problem type = %q, want internal", prob.Type)
	}
}

// A cancelled request context ends the handler promptly (client disconnect) — it returns rather than
// parking on the held-open stream.
func TestResponseSSEClientDisconnect(t *testing.T) {
	fd := &internaltest.FakeDrive{StreamHold: true} // the stream stays open until ctx ends it
	h := server.New(readyDrive(fd))
	ctx, cancel := context.WithCancel(context.Background())
	cancel() // already disconnected
	req := httptest.NewRequest("GET", "/sessions/headless/claude/response", nil).WithContext(ctx)
	req.Header.Set("Authorization", "Bearer "+authToken)
	rec := httptest.NewRecorder()
	done := make(chan struct{})
	go func() { h.ServeHTTP(rec, req); close(done) }()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("handler did not return on a cancelled request context")
	}
	if rec.Code != http.StatusOK {
		t.Errorf("status = %d, want 200 (headers written before the disconnect)", rec.Code)
	}
}

// A worker shutdown broadcast ends a parked response stream promptly WITHOUT the client
// disconnecting (parity with /notifications), so graceful shutdown drains it.
func TestResponseSSEDrainsOnShutdown(t *testing.T) {
	hub := notify.New()
	rt := internaltest.MakeRuntimeWithNotifier(defaultOpts(), &internaltest.FakeSessions{}, hub)
	rt.Drive = &internaltest.FakeDrive{StreamHold: true}
	srv := httptest.NewServer(server.New(readyWith(rt)))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel() // the client stays connected; the drain is what ends the handler
	req, _ := http.NewRequestWithContext(ctx, "GET", srv.URL+"/sessions/headless/claude/response", nil)
	req.Header.Set("Authorization", "Bearer "+authToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("connect SSE: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}

	// Broadcast shutdown; the handler's shutdown arm fires and the stream ends (the body read returns).
	hub.Shutdown()
	done := make(chan struct{})
	go func() {
		buf := make([]byte, 256)
		for {
			if _, err := resp.Body.Read(buf); err != nil {
				break
			}
		}
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("response stream did not end on the worker shutdown broadcast")
	}
}

// --- localhost mirror + the bind boundary ------------------------------------

// The localhost headless ops answer unauthenticated (no token, no 401) and reach the same Drive.
func TestLocalHeadlessRoutes(t *testing.T) {
	fd := &internaltest.FakeDrive{CreateSnap: contracts.StatusSnapshot{Name: "claude", Mode: contracts.SessionModeHeadless, Title: "claude"}}
	h := localDrive(fd)

	if rec := doBody(t, h, "POST", "/local/sessions/headless", `{"agent":"a"}`); rec.Code != http.StatusOK {
		t.Fatalf("create = %d, want 200 (no token)", rec.Code)
	}
	if rec := doBody(t, h, "POST", "/local/sessions/headless/claude/messages", `{"message":"hi"}`); rec.Code != http.StatusAccepted {
		t.Fatalf("send = %d, want 202", rec.Code)
	}
	if rec := do(t, h, "POST", "/local/sessions/headless/claude/interrupt", ""); rec.Code != http.StatusNoContent {
		t.Fatalf("interrupt = %d, want 204", rec.Code)
	}
	if rec := do(t, h, "DELETE", "/local/sessions/claude", ""); rec.Code != http.StatusNoContent {
		t.Fatalf("end = %d, want 204", rec.Code)
	}
	if len(fd.SendCalls) != 1 || len(fd.InterruptCalls) != 1 || len(fd.EndCalls) != 1 {
		t.Errorf("drive calls: send=%d interrupt=%d end=%d, want 1 each", len(fd.SendCalls), len(fd.InterruptCalls), len(fd.EndCalls))
	}
}

// The localhost response SSE frames the same way, unauthenticated.
func TestLocalResponseSSE(t *testing.T) {
	fd := &internaltest.FakeDrive{StreamEvents: []runtime.StreamEvent{
		{Kind: runtime.StreamEventLog, Log: contracts.LogEvent{Line: "x", Offset: 2}},
		{Kind: runtime.StreamEventResult, Result: contracts.ResultEvent{Turn: 1}},
	}}
	rec := do(t, localDrive(fd), "GET", "/local/sessions/headless/claude/response", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	body := rec.Body.String()
	if !strings.Contains(body, "event: log\ndata: ") || !strings.Contains(body, "event: result\ndata: ") {
		t.Errorf("localhost response frames missing (body=%q)", body)
	}
}

// responseDoors are the two front doors of the response route — the token-wrapped ③ route and the
// unauthenticated localhost one, which share the handler — each GETting the query given.
var responseDoors = []struct {
	name string
	get  func(t *testing.T, fd *internaltest.FakeDrive, query string) *httptest.ResponseRecorder
}{
	{"surface3", func(t *testing.T, fd *internaltest.FakeDrive, query string) *httptest.ResponseRecorder {
		return do(t, server.New(readyDrive(fd)), "GET", "/sessions/headless/claude/response"+query, authToken)
	}},
	{"local", func(t *testing.T, fd *internaltest.FakeDrive, query string) *httptest.ResponseRecorder {
		return do(t, localDrive(fd), "GET", "/local/sessions/headless/claude/response"+query, "")
	}},
}

// With `format` absent or `condensed`, the stream is the condensed one, framed as it always was: each
// frame's JSON payload alone, no `id:` field.
func TestResponseSSECondensedFormatIsTheDefault(t *testing.T) {
	events := []runtime.StreamEvent{
		{Kind: runtime.StreamEventLog, Log: contracts.LogEvent{Line: "[init] started", Offset: 15}},
		{Kind: runtime.StreamEventMessage, Message: contracts.MessageEvent{Text: "Hi.", Final: true, Turn: 1, Offset: 60}},
		{Kind: runtime.StreamEventResult, Result: contracts.ResultEvent{Turn: 1}},
	}
	want := "event: log\ndata: {\"line\":\"[init] started\",\"offset\":15}\n\n" +
		"event: message\ndata: {\"final\":true,\"offset\":60,\"text\":\"Hi.\",\"turn\":1}\n\n" +
		"event: result\ndata: {\"turn\":1}\n\n"
	for _, door := range responseDoors {
		for _, query := range []string{"", "?format=condensed", "?format="} {
			t.Run(door.name+"/"+query, func(t *testing.T) {
				fd := &internaltest.FakeDrive{StreamEvents: events}
				rec := door.get(t, fd, query)
				if rec.Code != http.StatusOK {
					t.Fatalf("status = %d, want 200", rec.Code)
				}
				if fd.StreamOpened != "condensed" {
					t.Errorf("opened the %q stream, want the condensed one", fd.StreamOpened)
				}
				if body := rec.Body.String(); body != want {
					t.Errorf("body = %q, want %q", body, want)
				}
			})
		}
	}
}

// `format=raw` opens the raw stream: each raw frame's `data:` is its line as it is — a blank line
// included — and its `id:` the raw offset after the line; a tagged frame, and no other, carries a
// `tag:` field between the two; the result and incomplete frames are framed as in the condensed
// stream, and waitMs + offset reach the Drive as there.
func TestResponseSSERawFormat(t *testing.T) {
	line := `{"type":"stream_event","event":{"type":"content_block_delta","delta":{"type":"text_delta","text":" a \"b\""}}}`
	nudgeResult := `{"type":"result","subtype":"success","result":"WAITING"}`
	text := "done"
	for _, door := range responseDoors {
		t.Run(door.name, func(t *testing.T) {
			fd := &internaltest.FakeDrive{StreamEvents: []runtime.StreamEvent{
				{Kind: runtime.StreamEventRaw, Raw: runtime.RawFrame{Line: line, Offset: 120}},
				{Kind: runtime.StreamEventRaw, Raw: runtime.RawFrame{Line: "", Offset: 121}},
				{Kind: runtime.StreamEventRaw, Raw: runtime.RawFrame{Line: nudgeResult, Offset: 160, Tag: "nudge"}},
				{Kind: runtime.StreamEventResult, Result: contracts.ResultEvent{Turn: 2, Result: &text}},
			}}
			rec := door.get(t, fd, "?format=raw&waitMs=250&offset=42")
			if rec.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200", rec.Code)
			}
			if ct := rec.Header().Get("Content-Type"); ct != "text/event-stream" {
				t.Errorf("content-type = %q, want text/event-stream", ct)
			}
			if fd.StreamOpened != "raw" {
				t.Errorf("opened the %q stream, want the raw one", fd.StreamOpened)
			}
			want := "event: raw\nid: 120\ndata: " + line + "\n\n" +
				"event: raw\nid: 121\ndata: \n\n" +
				"event: raw\nid: 160\ntag: nudge\ndata: " + nudgeResult + "\n\n" +
				"event: result\ndata: {\"result\":\"done\",\"turn\":2}\n\n"
			if body := rec.Body.String(); body != want {
				t.Errorf("body = %q, want %q", body, want)
			}
			if fd.StreamOffset != 42 || fd.StreamWaitMs == nil || *fd.StreamWaitMs != 250 {
				t.Errorf("forwarded offset = %d, waitMs = %v; want 42 and 250", fd.StreamOffset, fd.StreamWaitMs)
			}
		})
	}

	fd := &internaltest.FakeDrive{StreamEvents: []runtime.StreamEvent{
		{Kind: runtime.StreamEventIncomplete, Status: contracts.HeadlessStatusBusy},
	}}
	rec := responseDoors[0].get(t, fd, "?format=raw&waitMs=0")
	if want := "event: incomplete\ndata: \"busy\"\n\n"; rec.Body.String() != want {
		t.Errorf("bounded raw body = %q, want %q", rec.Body.String(), want)
	}
}

// Any other `format` is refused 400 validation-error before a stream opens, on both front doors —
// never streamed as either format.
func TestResponseSSERejectsAnUnknownFormat(t *testing.T) {
	for _, door := range responseDoors {
		for _, format := range []string{"RAW", "json", "raw,condensed", "%20raw"} {
			t.Run(door.name+"/"+format, func(t *testing.T) {
				fd := &internaltest.FakeDrive{StreamEvents: []runtime.StreamEvent{
					{Kind: runtime.StreamEventResult, Result: contracts.ResultEvent{Turn: 1}},
				}}
				rec := door.get(t, fd, "?format="+format)
				if rec.Code != http.StatusBadRequest {
					t.Fatalf("status = %d, want 400", rec.Code)
				}
				var p contracts.Problem
				decode(t, rec, &p)
				if p.Type != string(contracts.ProblemTypeValidationError) || !strings.Contains(p.Title, "format") {
					t.Errorf("problem = %+v, want validation-error naming the format", p)
				}
				if fd.StreamOpened != "" {
					t.Errorf("opened the %q stream, want none", fd.StreamOpened)
				}
			})
		}
	}
}

// An unknown name on the raw stream is the same clean 404 problem as on the condensed one.
func TestResponseSSERawUnknown404(t *testing.T) {
	fd := &internaltest.FakeDrive{StreamErr: headless.ErrUnknownSession}
	rec := responseDoors[0].get(t, fd, "?format=raw")
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
		t.Errorf("content-type = %q, want problem+json (no SSE body)", ct)
	}
}

// The bind is the boundary: a /local/* headless path against the surface-③ pod-IP mux is 404 (never
// mounted there), and a ③ headless path against the localhost mux is 404.
func TestHeadlessBindBoundary(t *testing.T) {
	fd := &internaltest.FakeDrive{}
	third := server.New(readyDrive(fd))
	if rec := do(t, third, "POST", "/local/sessions/headless", authToken); rec.Code != http.StatusNotFound {
		t.Errorf("/local/sessions/headless on ③ mux = %d, want 404", rec.Code)
	}

	local := localDrive(&internaltest.FakeDrive{})
	if rec := do(t, local, "POST", "/sessions/headless", ""); rec.Code != http.StatusNotFound {
		t.Errorf("/sessions/headless on localhost mux = %d, want 404", rec.Code)
	}
}
