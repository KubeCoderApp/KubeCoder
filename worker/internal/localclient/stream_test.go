package localclient_test

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
)

// sseServer builds an httptest server that opens the SSE stream (200 + flush) then runs write against
// a flushing writer. write owns the frame cadence; when it returns the handler returns (EOF).
func sseServer(t *testing.T, write func(w http.ResponseWriter, f http.Flusher, r *http.Request)) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f, ok := w.(http.Flusher)
		if !ok {
			t.Fatal("httptest recorder is not a Flusher")
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		f.Flush()
		write(w, f, r)
	}))
}

// frame writes one SSE `event:/data:` block and flushes.
func frame(w http.ResponseWriter, f http.Flusher, eventType, data string) {
	fmt.Fprintf(w, "event: %s\ndata: %s\n\n", eventType, data)
	f.Flush()
}

// collect reads events off ch until it closes or the deadline fires, returning the events and whether
// the channel closed cleanly (false = the read timed out, i.e. the stream hung).
func collect(ch <-chan localclient.ResponseEvent, timeout time.Duration) (evs []localclient.ResponseEvent, closed bool) {
	deadline := time.After(timeout)
	for {
		select {
		case ev, ok := <-ch:
			if !ok {
				return evs, true
			}
			evs = append(evs, ev)
		case <-deadline:
			return evs, false
		}
	}
}

// TestStreamResponseBasic parses a log frame then a terminal result frame, in order, with the log
// carrying its offset cursor.
func TestStreamResponseBasic(t *testing.T) {
	srv := sseServer(t, func(w http.ResponseWriter, f http.Flusher, _ *http.Request) {
		frame(w, f, "log", `{"line":"thinking…","offset":42}`)
		frame(w, f, "result", `{"turn":1,"result":"the answer","isError":false}`)
	})
	defer srv.Close()

	ch, err := localclient.NewWithBaseURL(srv.URL).StreamResponse(context.Background(), "claude", nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	evs, closed := collect(ch, 5*time.Second)
	if !closed {
		t.Fatal("stream did not close within the deadline")
	}
	if len(evs) != 2 {
		t.Fatalf("got %d events, want 2 (log, result): %+v", len(evs), evs)
	}
	if evs[0].Kind != localclient.ResponseEventLog || evs[0].Log.Line != "thinking…" || evs[0].Log.Offset != 42 {
		t.Errorf("event[0] = %+v, want log{thinking…,42}", evs[0])
	}
	if evs[1].Kind != localclient.ResponseEventResult || evs[1].Result.Result == nil || *evs[1].Result.Result != "the answer" {
		t.Errorf("event[1] = %+v, want result{the answer}", evs[1])
	}
}

// TestStreamResponseParsesMessageFrame decodes a message frame — its whole text, final flag, turn
// and offset — between the log and the result.
func TestStreamResponseParsesMessageFrame(t *testing.T) {
	srv := sseServer(t, func(w http.ResponseWriter, f http.Flusher, _ *http.Request) {
		frame(w, f, "log", `{"line":"[text] Let me look.","offset":20}`)
		frame(w, f, "message", `{"text":"Let me look.\nThen fix it.","final":false,"turn":2,"offset":90}`)
		frame(w, f, "result", `{"turn":2,"result":"fixed"}`)
	})
	defer srv.Close()

	ch, err := localclient.NewWithBaseURL(srv.URL).StreamResponse(context.Background(), "claude", nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	evs, closed := collect(ch, 5*time.Second)
	if !closed || len(evs) != 3 {
		t.Fatalf("got %d events (closed=%v), want 3 (log, message, result): %+v", len(evs), closed, evs)
	}
	want := contracts.MessageEvent{Text: "Let me look.\nThen fix it.", Final: false, Turn: 2, Offset: 90}
	if evs[1].Kind != localclient.ResponseEventMessage || evs[1].Message != want {
		t.Errorf("event[1] = %+v, want message %+v", evs[1], want)
	}
}

// TestStreamResponseForwardsOffset threads the reconnect cursor into the query string.
func TestStreamResponseForwardsOffset(t *testing.T) {
	gotOffset := make(chan string, 1)
	srv := sseServer(t, func(w http.ResponseWriter, f http.Flusher, r *http.Request) {
		gotOffset <- r.URL.Query().Get("offset")
		frame(w, f, "result", `{"turn":1,"result":"x"}`)
	})
	defer srv.Close()

	ch, err := localclient.NewWithBaseURL(srv.URL).StreamResponse(context.Background(), "claude", nil, 137)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	collect(ch, 5*time.Second)
	if off := <-gotOffset; off != "137" {
		t.Fatalf("server saw offset=%q, want 137", off)
	}
}

// TestStreamResponseForwardsWaitMs bounds the stream with waitMs when one is given, a zero included,
// and leaves the parameter off when it is nil.
func TestStreamResponseForwardsWaitMs(t *testing.T) {
	zero := 0
	for _, tc := range []struct {
		name    string
		waitMs  *int
		present bool
		want    string
	}{
		{"zero", &zero, true, "0"},
		{"nil", nil, false, ""},
	} {
		gotWait := make(chan []string, 1)
		srv := sseServer(t, func(w http.ResponseWriter, f http.Flusher, r *http.Request) {
			gotWait <- r.URL.Query()["waitMs"]
			frame(w, f, "incomplete", `"idle"`)
		})

		ch, err := localclient.NewWithBaseURL(srv.URL).StreamResponse(context.Background(), "claude", tc.waitMs, 0)
		if err != nil {
			srv.Close()
			t.Fatalf("%s: StreamResponse: %v", tc.name, err)
		}
		collect(ch, 5*time.Second)
		srv.Close()
		got := <-gotWait
		if tc.present && (len(got) != 1 || got[0] != tc.want) {
			t.Errorf("%s: server saw waitMs=%v, want [%s]", tc.name, got, tc.want)
		}
		if !tc.present && len(got) != 0 {
			t.Errorf("%s: server saw waitMs=%v, want it absent", tc.name, got)
		}
	}
}

// TestStreamResponseNotFound maps a 404 at open to ErrNotFound, before any stream is returned.
func TestStreamResponseNotFound(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNotFound)
	}))
	defer srv.Close()
	if _, err := localclient.NewWithBaseURL(srv.URL).StreamResponse(context.Background(), "nope", nil, 0); !errors.Is(err, localclient.ErrNotFound) {
		t.Fatalf("StreamResponse(unknown) err = %v, want ErrNotFound", err)
	}
}

// TestStreamResponseSurvivesPastTenSeconds is the M-R3 POSITIVE regression (must genuinely run past
// 10 s wall-clock). It drives the REAL streaming consumer against a server that trickles keepalives
// and a log for ~11 s, then delivers the terminal result — proving the dedicated no-total-Timeout
// client survives a turn longer than the shared 10 s buffered client's total deadline. A buggy shared
// client (http.Client{Timeout: 10*time.Second}) would abort at 10 s and never see the result; this
// asserts the result arrives past the 10 s mark. It is skipped under `go test -short`.
func TestStreamResponseSurvivesPastTenSeconds(t *testing.T) {
	if testing.Short() {
		t.Skip("skipping the real >10s streaming survival run under -short")
	}
	srv := sseServer(t, func(w http.ResponseWriter, f http.Flusher, r *http.Request) {
		// Trickle a heartbeat every second for 11 s (past the 10 s shared-client total deadline),
		// then the terminal result. Each heartbeat/frame resets the consumer's idle deadline.
		for i := 0; i < 11; i++ {
			select {
			case <-r.Context().Done():
				return
			case <-time.After(1 * time.Second):
			}
			fmt.Fprint(w, ": keepalive\n\n")
			f.Flush()
		}
		frame(w, f, "log", `{"line":"still working","offset":7}`)
		frame(w, f, "result", `{"turn":1,"result":"done at last"}`)
	})
	defer srv.Close()

	start := time.Now()
	ch, err := localclient.NewWithBaseURL(srv.URL).StreamResponse(context.Background(), "claude", nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	evs, closed := collect(ch, 30*time.Second)
	elapsed := time.Since(start)
	if !closed {
		t.Fatal("stream did not close within the deadline (consumer hung)")
	}
	if elapsed < 10*time.Second {
		t.Fatalf("terminal result arrived after %s, want > 10s (the test must exercise a genuinely long turn)", elapsed)
	}
	var gotResult bool
	for _, ev := range evs {
		if ev.Kind == localclient.ResponseEventResult && ev.Result.Result != nil && *ev.Result.Result == "done at last" {
			gotResult = true
		}
	}
	if !gotResult {
		t.Fatalf("did not receive the terminal result past 10s; events = %+v", evs)
	}
}

// TestStreamResponseIdleDeadline is the M-R3 NEGATIVE regression (fast, seam-injected). With a tiny
// idle deadline injected, a genuinely stalled connection — the server opens the stream then sends no
// bytes and no heartbeat — fails PROMPTLY: the channel closes (a drop, no terminal result) well
// within a second, without a real long sleep. This covers the idle-deadline behaviour the positive
// test's real-elapsed proof does not.
func TestStreamResponseIdleDeadline(t *testing.T) {
	srv := sseServer(t, func(_ http.ResponseWriter, _ http.Flusher, r *http.Request) {
		<-r.Context().Done() // open, then stall until the client's idle deadline cancels the request
	})
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	c.SetStreamIdleTimeout(150 * time.Millisecond)
	ch, err := c.StreamResponse(context.Background(), "claude", nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	start := time.Now()
	evs, closed := collect(ch, 3*time.Second)
	if !closed {
		t.Fatal("stalled stream did not close (the idle deadline did not fire)")
	}
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Errorf("stalled stream took %s to close, want prompt (~150ms) via the idle deadline", elapsed)
	}
	for _, ev := range evs {
		if ev.Kind == localclient.ResponseEventResult {
			t.Errorf("a stalled stream yielded a result event %+v, want none (a drop)", ev)
		}
	}
}
