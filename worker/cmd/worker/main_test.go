package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"sync"
	"syscall"
	"testing"
	"time"
)

// recordingHandler captures the slog Records serveLoop emits through the default logger. Mutex-guarded:
// serveLoop logs from its own goroutine in these tests.
type recordingHandler struct {
	mu      sync.Mutex
	records []slog.Record
}

func (h *recordingHandler) Enabled(context.Context, slog.Level) bool { return true }

func (h *recordingHandler) Handle(_ context.Context, r slog.Record) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.records = append(h.records, r.Clone())
	return nil
}

func (h *recordingHandler) WithAttrs([]slog.Attr) slog.Handler { return h }
func (h *recordingHandler) WithGroup(string) slog.Handler      { return h }

// errorMessages returns the messages of every ERROR-level record captured.
func (h *recordingHandler) errorMessages() []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out []string
	for _, r := range h.records {
		if r.Level == slog.LevelError {
			out = append(out, r.Message)
		}
	}
	return out
}

// captureLogs installs a recording handler as the default logger for the test (serveLoop logs through
// the package-level slog functions), restoring the prior default on cleanup.
func captureLogs(t *testing.T) *recordingHandler {
	t.Helper()
	h := &recordingHandler{}
	prev := slog.Default()
	slog.SetDefault(slog.New(h))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return h
}

// fakeServer is a scripted httpServer: ListenAndServe blocks until Shutdown is called (then
// returns http.ErrServerClosed) unless serveErr is set, in which case it returns that error
// immediately (modelling a bind/serve failure).
type fakeServer struct {
	serveErr error // when set, ListenAndServe returns this immediately

	// rec/recLabel, when set, record this server's Shutdown into a shared orderRecorder so the
	// teardown-ordering test can prove the unregister runs last.
	rec      *orderRecorder
	recLabel string

	mu            sync.Mutex
	shutdownCh    chan struct{}
	shutdownCalls int
	shutdownErr   error
}

func newFakeServer() *fakeServer {
	return &fakeServer{shutdownCh: make(chan struct{})}
}

// newFakeServerOrdered builds a fakeServer that records its Shutdown into rec under label.
func newFakeServerOrdered(rec *orderRecorder, label string) *fakeServer {
	return &fakeServer{shutdownCh: make(chan struct{}), rec: rec, recLabel: label}
}

func (f *fakeServer) ListenAndServe() error {
	if f.serveErr != nil {
		return f.serveErr
	}
	<-f.shutdownCh // block until Shutdown closes it
	return http.ErrServerClosed
}

func (f *fakeServer) Shutdown(_ context.Context) error {
	f.mu.Lock()
	f.shutdownCalls++
	f.mu.Unlock()
	if f.rec != nil {
		f.rec.record(f.recLabel)
	}
	select {
	case <-f.shutdownCh:
	default:
		close(f.shutdownCh)
	}
	return f.shutdownErr
}

func (f *fakeServer) calls() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.shutdownCalls
}

// orderRecorder records the relative order of the teardown steps (flip, the three Shutdowns, the
// unregister) so the ordering assertions can prove the unregister runs LAST. fakeServer's Shutdown
// records into it via the shared recorder the test installs.
type orderRecorder struct {
	mu    sync.Mutex
	order []string
}

func (r *orderRecorder) record(step string) {
	r.mu.Lock()
	r.order = append(r.order, step)
	r.mu.Unlock()
}

func (r *orderRecorder) snapshot() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	out := make([]string, len(r.order))
	copy(out, r.order)
	return out
}

func (r *orderRecorder) count(step string) int {
	n := 0
	for _, s := range r.snapshot() {
		if s == step {
			n++
		}
	}
	return n
}

// indexOf returns the position of the FIRST occurrence of step, or -1.
func indexOf(order []string, step string) int {
	for i, s := range order {
		if s == step {
			return i
		}
	}
	return -1
}

// TS-04-01 (WK-07/RE-04): on the SIGTERM path the flip runs once, all three servers Shutdown once,
// the unregister runs EXACTLY ONCE and AFTER the flip + all three Shutdowns, and serveLoop returns
// nil. (A Shutdown-induced ErrServerClosed is treated as clean.)
func TestServeLoopGracefulShutdown(t *testing.T) {
	rec := &orderRecorder{}
	srv := newFakeServerOrdered(rec, "shutdown-srv")
	localSrv := newFakeServerOrdered(rec, "shutdown-local")
	mcpSrv := newFakeServerOrdered(rec, "shutdown-mcp")
	flip := func() error { rec.record("flip"); return nil }
	unregister := func() { rec.record("unregister") }

	done := make(chan error, 1)
	go func() { done <- serveLoop(srv, localSrv, mcpSrv, func() {}, flip, func() {}, unregister) }()

	// Give serveLoop time to install its signal handler + start serving, then deliver SIGTERM
	// to this process — serveLoop's signal.Notify intercepts it (it does not kill the test).
	time.Sleep(50 * time.Millisecond)
	if err := syscall.Kill(syscall.Getpid(), syscall.SIGTERM); err != nil {
		t.Fatalf("kill: %v", err)
	}

	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("serveLoop returned %v, want nil on graceful shutdown", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("serveLoop did not return after SIGTERM")
	}
	if got := rec.count("flip"); got != 1 {
		t.Errorf("flip called %d times, want 1", got)
	}
	if srv.calls() != 1 || localSrv.calls() != 1 || mcpSrv.calls() != 1 {
		t.Errorf("shutdown calls = (srv %d, local %d, mcp %d), want (1,1,1)",
			srv.calls(), localSrv.calls(), mcpSrv.calls())
	}
	if got := rec.count("unregister"); got != 1 {
		t.Fatalf("unregister called %d times, want exactly 1", got)
	}
	// The unregister is LAST: after the flip and after all three Shutdowns.
	order := rec.snapshot()
	uregIdx := indexOf(order, "unregister")
	for _, step := range []string{"flip", "shutdown-srv", "shutdown-local", "shutdown-mcp"} {
		idx := indexOf(order, step)
		if idx < 0 {
			t.Errorf("teardown step %q never ran; order=%v", step, order)
			continue
		}
		if idx >= uregIdx {
			t.Errorf("unregister (idx %d) must run AFTER %q (idx %d); order=%v", uregIdx, step, idx, order)
		}
	}
}

// TS-04-02 (RE-04): an unregister that records-then-errors does not abort the rest of teardown — the
// flip + all three Shutdowns still ran and serveLoop still returns nil.
func TestServeLoopUnregisterErrorDoesNotAbortTeardown(t *testing.T) {
	rec := &orderRecorder{}
	srv := newFakeServerOrdered(rec, "shutdown-srv")
	localSrv := newFakeServerOrdered(rec, "shutdown-local")
	mcpSrv := newFakeServerOrdered(rec, "shutdown-mcp")
	flip := func() error { rec.record("flip"); return nil }
	// A best-effort unregister "fails" — it records that it ran and returns (the closure swallows
	// any error inside CodeTunnel.Unregister, so serveLoop's parameter is a plain func()).
	unregister := func() { rec.record("unregister-errored") }

	done := make(chan error, 1)
	go func() { done <- serveLoop(srv, localSrv, mcpSrv, func() {}, flip, func() {}, unregister) }()

	time.Sleep(50 * time.Millisecond)
	if err := syscall.Kill(syscall.Getpid(), syscall.SIGTERM); err != nil {
		t.Fatalf("kill: %v", err)
	}

	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("serveLoop returned %v, want nil despite a failing unregister", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("serveLoop did not return after SIGTERM")
	}
	if rec.count("flip") != 1 {
		t.Errorf("flip should still have run once; order=%v", rec.snapshot())
	}
	if srv.calls() != 1 || localSrv.calls() != 1 || mcpSrv.calls() != 1 {
		t.Errorf("all three Shutdowns should still have run; order=%v", rec.snapshot())
	}
	if rec.count("unregister-errored") != 1 {
		t.Errorf("the (failing) unregister should still have run once; order=%v", rec.snapshot())
	}
}

// TS-04-04 (CT-07): a FAILING flip — the SIGTERM registry persist — makes serveLoop log NOTHING of its
// own. The session manager's sole registry writer already logged that one failed write (path + error +
// "op", "sigterm-flip"); a caller-side line here would be the SECOND error line for a single failure,
// which is exactly the double-log this task removed (#198). serveLoop still continues teardown
// best-effort and returns nil. This is the guard for the removed log in serveLoop's OWN package — the
// in-package manager test cannot observe it, because the duplicate never lived at that layer.
func TestServeLoopFlipFailureIsNotLoggedAgain(t *testing.T) {
	h := captureLogs(t)
	rec := &orderRecorder{}
	srv := newFakeServerOrdered(rec, "shutdown-srv")
	localSrv := newFakeServerOrdered(rec, "shutdown-local")
	mcpSrv := newFakeServerOrdered(rec, "shutdown-mcp")
	// The manager's write() returns its error AFTER logging it; the flip closure hands that same error
	// to serveLoop.
	flip := func() error {
		rec.record("flip")
		return errors.New("open /var/lib/kubecoder-worker/runtime-state.json.tmp: permission denied")
	}
	unregister := func() { rec.record("unregister") }

	done := make(chan error, 1)
	go func() { done <- serveLoop(srv, localSrv, mcpSrv, func() {}, flip, func() {}, unregister) }()

	time.Sleep(50 * time.Millisecond)
	if err := syscall.Kill(syscall.Getpid(), syscall.SIGTERM); err != nil {
		t.Fatalf("kill: %v", err)
	}

	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("serveLoop returned %v, want nil (a failed flip does not abort teardown)", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("serveLoop did not return after SIGTERM")
	}
	if msgs := h.errorMessages(); len(msgs) != 0 {
		t.Errorf("serveLoop emitted %d error line(s) %v for the failed flip, want 0 — the sole registry writer already logged it", len(msgs), msgs)
	}
	// Teardown still completed best-effort despite the failed persist.
	if rec.count("flip") != 1 || rec.count("unregister") != 1 {
		t.Errorf("teardown did not complete after a failed flip; order=%v", rec.snapshot())
	}
	if srv.calls() != 1 || localSrv.calls() != 1 || mcpSrv.calls() != 1 {
		t.Errorf("all three Shutdowns should still run after a failed flip; order=%v", rec.snapshot())
	}
}

// TS-09-02 / TS-04-03: a non-ErrServerClosed error from the LOCALHOST listener propagates OUT of
// serveLoop (it is fatal, symmetric with serveErr) — NOT swallowed until SIGTERM — and the fatal
// path returns BEFORE the teardown, so the unregister is NEVER called there (RE-04).
func TestServeLoopLocalListenerFailureFatal(t *testing.T) {
	srv := newFakeServer()
	bindErr := fmt.Errorf("listen 127.0.0.1:44556: address already in use")
	localSrv := &fakeServer{serveErr: bindErr, shutdownCh: make(chan struct{})}
	mcpSrv := newFakeServer()
	var unregisters int
	unregister := func() { unregisters++ }

	done := make(chan error, 1)
	go func() {
		done <- serveLoop(srv, localSrv, mcpSrv, func() {}, func() error { return nil }, func() {}, unregister)
	}()

	select {
	case err := <-done:
		if err == nil {
			t.Fatal("serveLoop returned nil, want the localhost bind error propagated")
		}
		if !errors.Is(err, bindErr) {
			t.Fatalf("serveLoop returned %v, want the localhost bind error", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("serveLoop did not return on a localhost bind failure")
	}
	if unregisters != 0 {
		t.Errorf("unregister called %d times on the fatal-listener path, want 0 (returns before teardown)", unregisters)
	}
	// Unblock the other fake servers' goroutines so they do not leak.
	_ = srv.Shutdown(context.Background())
	_ = mcpSrv.Shutdown(context.Background())
}

// A non-ErrServerClosed error from the SURFACE-③ listener is also fatal (the symmetric arm).
func TestServeLoopSurfaceListenerFailureFatal(t *testing.T) {
	bindErr := fmt.Errorf("listen 0.0.0.0:44555: address already in use")
	srv := &fakeServer{serveErr: bindErr, shutdownCh: make(chan struct{})}
	localSrv := newFakeServer()
	mcpSrv := newFakeServer()

	done := make(chan error, 1)
	go func() {
		done <- serveLoop(srv, localSrv, mcpSrv, func() {}, func() error { return nil }, func() {}, func() {})
	}()

	select {
	case err := <-done:
		if !errors.Is(err, bindErr) {
			t.Fatalf("serveLoop returned %v, want the surface-③ bind error", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("serveLoop did not return on a surface-③ bind failure")
	}
	_ = localSrv.Shutdown(context.Background())
	_ = mcpSrv.Shutdown(context.Background())
}

// TS-08-01: a non-ErrServerClosed error from the MCP listener is also fatal — symmetric with the
// other two listeners (the third-listener fatal-on-bind case).
func TestServeLoopMCPListenerFailureFatal(t *testing.T) {
	srv := newFakeServer()
	localSrv := newFakeServer()
	bindErr := fmt.Errorf("listen 127.0.0.1:44557: address already in use")
	mcpSrv := &fakeServer{serveErr: bindErr, shutdownCh: make(chan struct{})}

	done := make(chan error, 1)
	go func() {
		done <- serveLoop(srv, localSrv, mcpSrv, func() {}, func() error { return nil }, func() {}, func() {})
	}()

	select {
	case err := <-done:
		if err == nil {
			t.Fatal("serveLoop returned nil, want the MCP bind error propagated")
		}
		if !errors.Is(err, bindErr) {
			t.Fatalf("serveLoop returned %v, want the MCP bind error", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("serveLoop did not return on an MCP bind failure")
	}
	_ = srv.Shutdown(context.Background())
	_ = localSrv.Shutdown(context.Background())
}

// drainGatedServer models a held-open SSE stream: its Shutdown BLOCKS until the drain trigger has
// fired (closed `drained`), so serveLoop only completes if it calls drain() BEFORE the Shutdowns.
// The existing instant-return fakes hide the bug this proves (the drain path is actually exercised).
type drainGatedServer struct {
	drained    chan struct{}
	shutdownCh chan struct{}

	mu            sync.Mutex
	shutdownCalls int
}

func newDrainGatedServer(drained chan struct{}) *drainGatedServer {
	return &drainGatedServer{drained: drained, shutdownCh: make(chan struct{})}
}

func (f *drainGatedServer) ListenAndServe() error {
	<-f.shutdownCh // block until Shutdown closes it
	return http.ErrServerClosed
}

func (f *drainGatedServer) Shutdown(ctx context.Context) error {
	f.mu.Lock()
	f.shutdownCalls++
	f.mu.Unlock()
	// Block until the stream is drained (or the deadline fires) — models Shutdown waiting on a parked
	// handler that only ends once the hub broadcast (drain) closes it. If serveLoop called Shutdown
	// BEFORE drain, this would block until the 10s ctx deadline and the test's 2s guard would fire.
	select {
	case <-f.drained:
	case <-ctx.Done():
	}
	select {
	case <-f.shutdownCh:
	default:
		close(f.shutdownCh)
	}
	return nil
}

// TS-01-01 (WK-03): a fake httpServer whose Shutdown blocks until the drain trigger fires proves
// serveLoop calls drain() BEFORE the Shutdowns — the blocking Shutdown then completes and serveLoop
// returns nil promptly (well under the 2s guard).
func TestServeLoopDrainsHeldOpenStreamBeforeShutdown(t *testing.T) {
	drained := make(chan struct{})
	srv := newDrainGatedServer(drained)
	localSrv := newFakeServer()
	mcpSrv := newFakeServer()
	// Production wires drain to broadcast shutdown on both hubs; here it unblocks the held-open
	// Shutdown, standing in for the hub close that ends the parked SSE handler.
	drain := func() { close(drained) }

	done := make(chan error, 1)
	go func() {
		done <- serveLoop(srv, localSrv, mcpSrv, func() {}, func() error { return nil }, drain, func() {})
	}()

	time.Sleep(50 * time.Millisecond)
	if err := syscall.Kill(syscall.Getpid(), syscall.SIGTERM); err != nil {
		t.Fatalf("kill: %v", err)
	}

	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("serveLoop returned %v, want nil (drain ran before the blocking Shutdown)", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("serveLoop did not return — drain did not run before the held-open Shutdown")
	}
	if got := srv.shutdownCalls; got != 1 {
		t.Errorf("held-open server Shutdown called %d times, want 1", got)
	}
}

// capturingServer records the context passed to its Shutdown so the WK-02 test can assert each of
// the three listeners gets its OWN context.WithTimeout (a distinct object with a future deadline).
type capturingServer struct {
	shutdownCh chan struct{}

	mu  sync.Mutex
	ctx context.Context
}

func newCapturingServer() *capturingServer { return &capturingServer{shutdownCh: make(chan struct{})} }

func (f *capturingServer) ListenAndServe() error {
	<-f.shutdownCh
	return http.ErrServerClosed
}

func (f *capturingServer) Shutdown(ctx context.Context) error {
	f.mu.Lock()
	f.ctx = ctx
	f.mu.Unlock()
	select {
	case <-f.shutdownCh:
	default:
		close(f.shutdownCh)
	}
	return nil
}

func (f *capturingServer) capturedCtx() context.Context {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.ctx
}

// TS-01-02 (WK-02): each of the three Shutdown calls receives its OWN context.WithTimeout — the
// three captured contexts are pairwise DISTINCT (not one shared object) and each has a deadline in
// the future. Deterministic: it asserts the context objects, not any wall-clock timing.
func TestServeLoopEachShutdownGetsOwnDeadline(t *testing.T) {
	srv := newCapturingServer()
	localSrv := newCapturingServer()
	mcpSrv := newCapturingServer()

	done := make(chan error, 1)
	go func() {
		done <- serveLoop(srv, localSrv, mcpSrv, func() {}, func() error { return nil }, func() {}, func() {})
	}()

	time.Sleep(50 * time.Millisecond)
	if err := syscall.Kill(syscall.Getpid(), syscall.SIGTERM); err != nil {
		t.Fatalf("kill: %v", err)
	}
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("serveLoop returned %v, want nil", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("serveLoop did not return after SIGTERM")
	}

	ctxs := []context.Context{srv.capturedCtx(), localSrv.capturedCtx(), mcpSrv.capturedCtx()}
	for i, c := range ctxs {
		if c == nil {
			t.Fatalf("server %d captured no Shutdown context", i)
		}
		dl, ok := c.Deadline()
		if !ok {
			t.Errorf("server %d Shutdown ctx has no deadline, want context.WithTimeout", i)
		} else if !dl.After(time.Now()) {
			t.Errorf("server %d Shutdown ctx deadline %v is not in the future", i, dl)
		}
	}
	// Pairwise DISTINCT objects: a single shared ctx would compare == across the three servers.
	if ctxs[0] == ctxs[1] || ctxs[0] == ctxs[2] || ctxs[1] == ctxs[2] {
		t.Errorf("Shutdown contexts are not pairwise distinct — each server must get its OWN context.WithTimeout")
	}
}
