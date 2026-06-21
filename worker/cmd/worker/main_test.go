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

// --- TS-06: subcommand dispatch ---

func TestDispatch(t *testing.T) {
	cases := []struct {
		args []string
		want mode
	}{
		{[]string{"worker", "reconnect"}, modeReconnect},             // TS-06-02 (unchanged by cexec)
		{[]string{"worker", "start-session"}, modeStartSession},      // TS-06-02 (unchanged by cexec)
		{[]string{"worker", "cexec", "esp-idf", "build"}, modeCExec}, // TS-06-01
		{[]string{"worker"}, modeServe},                              // TS-06-02 (no subcommand)
		{[]string{"worker", "bogus"}, modeServe},                     // TS-06-02 (unknown)
	}
	for _, c := range cases {
		if got := dispatch(c.args); got != c.want {
			t.Errorf("dispatch(%v) = %d, want %d", c.args, got, c.want)
		}
	}
}

// fakeServer is a scripted httpServer: ListenAndServe blocks until Shutdown is called (then
// returns http.ErrServerClosed) unless serveErr is set, in which case it returns that error
// immediately (modelling a bind/serve failure).
type fakeServer struct {
	serveErr error // when set, ListenAndServe returns this immediately

	mu            sync.Mutex
	shutdownCh    chan struct{}
	shutdownCalls int
	shutdownErr   error
}

func newFakeServer() *fakeServer {
	return &fakeServer{shutdownCh: make(chan struct{})}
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

// TS-08-02 / TS-09-01: on the SIGTERM path all three servers Shutdown without error and
// serveLoop returns cleanly; the flip runs once; a Shutdown-induced ErrServerClosed is treated
// as clean.
func TestServeLoopGracefulShutdown(t *testing.T) {
	srv := newFakeServer()
	localSrv := newFakeServer()
	mcpSrv := newFakeServer()
	var flips int
	flip := func() error { flips++; return nil }

	done := make(chan error, 1)
	go func() { done <- serveLoop(srv, localSrv, mcpSrv, func() {}, flip) }()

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
	if flips != 1 {
		t.Errorf("flip called %d times, want 1", flips)
	}
	if srv.calls() != 1 || localSrv.calls() != 1 || mcpSrv.calls() != 1 {
		t.Errorf("shutdown calls = (srv %d, local %d, mcp %d), want (1,1,1)",
			srv.calls(), localSrv.calls(), mcpSrv.calls())
	}
}

// TS-09-02: a non-ErrServerClosed error from the LOCALHOST listener propagates OUT of serveLoop
// (it is fatal, symmetric with serveErr) — NOT swallowed until SIGTERM.
func TestServeLoopLocalListenerFailureFatal(t *testing.T) {
	srv := newFakeServer()
	bindErr := fmt.Errorf("listen 127.0.0.1:44556: address already in use")
	localSrv := &fakeServer{serveErr: bindErr, shutdownCh: make(chan struct{})}
	mcpSrv := newFakeServer()

	done := make(chan error, 1)
	go func() { done <- serveLoop(srv, localSrv, mcpSrv, func() {}, func() error { return nil }) }()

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
	go func() { done <- serveLoop(srv, localSrv, mcpSrv, func() {}, func() error { return nil }) }()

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
	go func() { done <- serveLoop(srv, localSrv, mcpSrv, func() {}, func() error { return nil }) }()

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
