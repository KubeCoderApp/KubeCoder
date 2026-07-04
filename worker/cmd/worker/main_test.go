package main

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"sync"
	"syscall"
	"testing"
	"time"
)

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

// heldOpenServer models a listener carrying a long-lived stream (e.g. the SSE handlers or the MCP
// hanging GET): its Shutdown BLOCKS until externally signalled that the stream has ended (the
// shared streamEnded channel, closed by the test's cancelStreams) before completing — proving
// that serveLoop's cancelStreams call is what unblocks the drain (WK-01/WK-03, card #91). A fake
// whose Shutdown returns instantly (like fakeServer above) would hide a serveLoop that forgot to
// call — or mis-ordered — cancelStreams relative to the three Shutdown calls.
type heldOpenServer struct {
	streamEnded chan struct{} // shared across all three fakes; closed by the test's cancelStreams
	shutdownCh  chan struct{} // per-fake; closed once ITS Shutdown decides to let ListenAndServe return

	mu            sync.Mutex
	shutdownCalls int
}

func newHeldOpenServer(streamEnded chan struct{}) *heldOpenServer {
	return &heldOpenServer{streamEnded: streamEnded, shutdownCh: make(chan struct{})}
}

func (h *heldOpenServer) ListenAndServe() error {
	<-h.shutdownCh
	return http.ErrServerClosed
}

func (h *heldOpenServer) Shutdown(_ context.Context) error {
	h.mu.Lock()
	h.shutdownCalls++
	h.mu.Unlock()

	// Block until the stream has ended — mirroring how a real http.Server.Shutdown waits for an
	// active long-lived request (the SSE handlers / the MCP hanging GET) to actually finish before
	// it returns. Production-side, that happens because cancelStreams marks the request's context
	// Done, letting the handler's own ctx.Done() select return. Here streamEnded is closed
	// directly by the test's cancelStreams closure, so this Shutdown call proves it only unblocks
	// AFTER cancelStreams has fired.
	<-h.streamEnded

	select {
	case <-h.shutdownCh:
	default:
		close(h.shutdownCh)
	}
	return nil
}

func (h *heldOpenServer) calls() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.shutdownCalls
}

// TS-01-01/03 (WK-01/WK-03, card #91): serveLoop calls cancelStreams BEFORE any of the three
// Shutdown calls can complete — each fake's Shutdown blocks on the shared streamEnded channel,
// which is closed ONLY by the cancelStreams closure passed into serveLoop. If serveLoop forgot to
// call cancelStreams (or called it too late, e.g. after all three Shutdowns), every Shutdown call
// would block forever and this test would time out; instead it returns comfortably within the 2s
// bound, proving the drain actually happened.
func TestServeLoopCancelStreamsUnblocksAllThreeShutdowns(t *testing.T) {
	streamEnded := make(chan struct{})
	srv := newHeldOpenServer(streamEnded)
	localSrv := newHeldOpenServer(streamEnded)
	mcpSrv := newHeldOpenServer(streamEnded)
	cancelStreams := func() { close(streamEnded) }

	done := make(chan error, 1)
	go func() {
		done <- serveLoop(srv, localSrv, mcpSrv, func() {}, func() error { return nil }, cancelStreams, func() {})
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
		t.Fatal("serveLoop did not return after SIGTERM — a serveLoop that forgot to call (or mis-ordered) cancelStreams would hang here, since every fake's Shutdown blocks on the stream ending")
	}
	if srv.calls() != 1 || localSrv.calls() != 1 || mcpSrv.calls() != 1 {
		t.Errorf("shutdown calls = (srv %d, local %d, mcp %d), want (1,1,1)",
			srv.calls(), localSrv.calls(), mcpSrv.calls())
	}
}

// deadlineCapturingServer records the ctx.Deadline() its Shutdown call received and can optionally
// sleep before returning (modelling a slow first drain) — used to prove each listener gets its OWN
// fresh per-listener Shutdown deadline (TS-01-02), not a single shared one.
type deadlineCapturingServer struct {
	shutdownSleep time.Duration
	shutdownCh    chan struct{}

	mu       sync.Mutex
	deadline time.Time
	hasDL    bool
}

func newDeadlineCapturingServer() *deadlineCapturingServer {
	return &deadlineCapturingServer{shutdownCh: make(chan struct{})}
}

func (d *deadlineCapturingServer) ListenAndServe() error {
	<-d.shutdownCh
	return http.ErrServerClosed
}

func (d *deadlineCapturingServer) Shutdown(ctx context.Context) error {
	d.mu.Lock()
	if dl, ok := ctx.Deadline(); ok {
		d.deadline = dl
		d.hasDL = true
	}
	d.mu.Unlock()

	if d.shutdownSleep > 0 {
		time.Sleep(d.shutdownSleep)
	}

	select {
	case <-d.shutdownCh:
	default:
		close(d.shutdownCh)
	}
	return nil
}

func (d *deadlineCapturingServer) getDeadline() (time.Time, bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.deadline, d.hasDL
}

// TS-01-02: each listener's Shutdown gets its OWN fresh context.WithTimeout deadline, created
// right before ITS OWN Shutdown call — not one shared deadline computed once up front. srv AND
// localSrv each deliberately sleep ~400ms (a slow drain) before returning, so BOTH consecutive
// deadline gaps (local−srv and mcp−local) are separated by a real, non-negligible interval;
// asserting on the RELATIVE separation between consecutive captured deadlines (not their absolute
// magnitude, which would flake against the hard 10s shutdownTimeout const) proves this: a single
// shared context would yield ~identical deadlines across all three (both gaps ~0, failing both gap
// checks), whereas three independent per-listener contexts yield monotonically LATER deadlines
// each separated by roughly the PRECEDING listener's injected slow-drain sleep. Sleeping on
// localSrv too is what backs the mcp−local gap with a real interval, so the check no longer leans
// on a bare strict After() between two near-adjacent time.Now() readings.
func TestServeLoopEachListenerGetsIndependentShutdownDeadline(t *testing.T) {
	srv := newDeadlineCapturingServer()
	srv.shutdownSleep = 400 * time.Millisecond
	localSrv := newDeadlineCapturingServer()
	localSrv.shutdownSleep = 400 * time.Millisecond
	mcpSrv := newDeadlineCapturingServer()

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
	case <-time.After(3 * time.Second):
		t.Fatal("serveLoop did not return after SIGTERM")
	}

	srvDL, ok := srv.getDeadline()
	if !ok {
		t.Fatal("srv.Shutdown never received a deadline")
	}
	localDL, ok := localSrv.getDeadline()
	if !ok {
		t.Fatal("localSrv.Shutdown never received a deadline")
	}
	mcpDL, ok := mcpSrv.getDeadline()
	if !ok {
		t.Fatal("mcpSrv.Shutdown never received a deadline")
	}

	if !localDL.After(srvDL) {
		t.Errorf("localSrv deadline %v is not strictly after srv's %v (listeners are not getting independent deadlines)", localDL, srvDL)
	}
	if !mcpDL.After(localDL) {
		t.Errorf("mcpSrv deadline %v is not strictly after localSrv's %v (listeners are not getting independent deadlines)", mcpDL, localDL)
	}
	// Each gap must be roughly the injected ~400ms slow drain on the PRECEDING listener — a
	// generous lower bound that is immune to scheduling jitter while still being far larger than
	// the ~0 separation a single shared deadline would produce. Both srv and localSrv sleep, so
	// both consecutive gaps are backed by a real interval (no reliance on a bare strict After()
	// between two near-adjacent time.Now() readings).
	if gap := localDL.Sub(srvDL); gap < 150*time.Millisecond {
		t.Errorf("localSrv deadline is only %v after srv's, want roughly the ~400ms injected slow-drain sleep", gap)
	}
	if gap := mcpDL.Sub(localDL); gap < 150*time.Millisecond {
		t.Errorf("mcpSrv deadline is only %v after localSrv's, want roughly the ~400ms injected slow-drain sleep", gap)
	}
}
