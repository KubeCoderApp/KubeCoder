// Package server (in-package tests, NOT server_test): notifyHandler and openEventsHandler are
// unexported, so driving them directly requires a test file IN this package. This file proves the
// server-initiated-cancellation scenario a cancelled http.Server.BaseContext produces (Task 1 /
// card #91, cmd/worker/main.go's cancelStreams): the handler's request context is cancelled
// DIRECTLY — no client disconnect, no body close — and the handler goroutine must still return
// promptly. The existing server_test.go-level coverage (notify_test.go / localopen_test.go) only
// exercises a REAL client disconnect (cancel the client ctx + close resp.Body over a real
// httptest.Server); this file complements it with the distinct server-side-only cancellation path.
package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

// TS-02-01 (WK-01/WK-03, card #91): notifyHandler returns promptly when its request's context is
// cancelled directly — the exact mechanism a cancelled BaseContext produces at SIGTERM, distinct
// from a client disconnecting.
func TestNotifyHandlerReturnsOnContextCancellationAlone(t *testing.T) {
	fn := internaltest.NewFakeNotifier()
	rt := internaltest.MakeRuntimeWithNotifier(internaltest.SettingsOpts{}, &internaltest.FakeSessions{}, fn)
	fn.Subscribe() // a subscriber, mirroring a real controller connection mid-stream

	req := httptest.NewRequest(http.MethodGet, "/notifications", nil)
	ctx, cancel := context.WithCancel(context.Background())
	req = req.WithContext(ctx)
	rec := httptest.NewRecorder()

	h := notifyHandler(rt)
	done := make(chan struct{})
	go func() {
		h(rec, req)
		close(done)
	}()

	// Give the handler a moment to reach its Subscribe + select loop, then cancel the request
	// context directly — no client/body-close of any kind.
	time.Sleep(20 * time.Millisecond)
	cancel()

	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("notifyHandler did not return promptly after its request context was cancelled directly")
	}
}

// TS-02-02: openEventsHandler mirrors TS-02-01 for the localhost open-session stream.
func TestOpenEventsHandlerReturnsOnContextCancellationAlone(t *testing.T) {
	rt := internaltest.MakeRuntime(internaltest.SettingsOpts{})
	rt.OpenSession.Subscribe() // a subscriber, mirroring the session-restore extension mid-stream

	req := httptest.NewRequest(http.MethodGet, "/local/sessions/events", nil)
	ctx, cancel := context.WithCancel(context.Background())
	req = req.WithContext(ctx)
	rec := httptest.NewRecorder()

	h := openEventsHandler(rt)
	done := make(chan struct{})
	go func() {
		h(rec, req)
		close(done)
	}()

	time.Sleep(20 * time.Millisecond)
	cancel()

	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("openEventsHandler did not return promptly after its request context was cancelled directly")
	}
}
