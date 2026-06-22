package main

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"reflect"
	"sync"
	"syscall"
	"testing"
	"time"
)

// --- TS-06: subcommand dispatch ---

// TestDispatch covers BOTH the mode classification and the exact post-classification arg offset
// for every invocation form. The arg-slice assertions are what pin the offsets so the two cexec
// forms (symlink → args[1:]; `worker cexec …` → args[2:]) and the `worker attach …` form
// (args[2:]) can never be transposed. wantArgs is asserted for modeCExec + modeAttach (the
// arg-bearing modes); for the other modes dispatch returns a nil slice.
func TestDispatch(t *testing.T) {
	cases := []struct {
		name     string
		args     []string
		wantMode mode
		wantArgs []string
	}{
		// worker-form subcommands keyed on args[1] (unchanged by the symlink fix).
		{"worker reconnect", []string{"worker", "reconnect"}, modeReconnect, nil},            // TS-06-02
		{"worker start-session", []string{"worker", "start-session"}, modeStartSession, nil}, // TS-06-02
		// `worker attach <name>` → attach args start AFTER the attach token (args[2:]). TS-02-01.
		{"worker attach", []string{"worker", "attach", "foo"}, modeAttach, []string{"foo"}},
		// `worker cexec …` → cexec args start AFTER the cexec token (args[2:]). AC-2.
		{"worker cexec", []string{"worker", "cexec", "esp-idf", "build"}, modeCExec, []string{"esp-idf", "build"}}, // TS-06-01
		// serve paths: no subcommand, unknown subcommand, and the entrypoint full path. AC-4.
		{"worker bare", []string{"worker"}, modeServe, nil},                                // TS-06-02 (no subcommand)
		{"worker bogus", []string{"worker", "bogus"}, modeServe, nil},                      // TS-06-02 (unknown)
		{"entrypoint full path", []string{"/opt/kubecoder-worker/worker"}, modeServe, nil}, // AC-4 (entrypoint → serve)
		{"entrypoint full path + args", []string{"/opt/kubecoder-worker/worker", "reconnect"}, modeReconnect, nil},
		// `worker attach …` invoked via the full entrypoint path → still modeAttach (basename
		// handling unaffected), args still args[2:]. TS-02-02.
		{"entrypoint full path attach", []string{"/opt/kubecoder-worker/worker", "attach", "foo"}, modeAttach, []string{"foo"}},

		// --- symlink form: basename of argv[0] is `cexec` → cexec mode, args = args[1:]. AC-1/AC-3. ---
		// Bare symlink → cexec mode with EMPTY args (flows to cexec.Run → usage error / exit 255, NOT serve). AC-3.
		{"symlink bare", []string{"cexec"}, modeCExec, []string{}},
		// Symlink with container + command → container is the FIRST cexec arg (args[1:]). AC-1.
		{"symlink full form", []string{"cexec", "toolbox", "echo", "hi"}, modeCExec, []string{"toolbox", "echo", "hi"}},
		// Symlink invoked via a full path → still detected by basename `cexec`. AC-1/AC-5.
		{"symlink full path", []string{"/opt/kubecoder-worker/cexec", "esp-idf", "build"}, modeCExec, []string{"esp-idf", "build"}},
		// Bare symlink via a full path → cexec mode, empty args (→ 255). AC-3.
		{"symlink full path bare", []string{"/opt/kubecoder-worker/cexec"}, modeCExec, []string{}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			gotMode, gotArgs := dispatch(c.args)
			if gotMode != c.wantMode {
				t.Errorf("dispatch(%v) mode = %d, want %d", c.args, gotMode, c.wantMode)
			}
			if (c.wantMode == modeCExec || c.wantMode == modeAttach) && !reflect.DeepEqual(gotArgs, c.wantArgs) {
				t.Errorf("dispatch(%v) args = %#v, want %#v", c.args, gotArgs, c.wantArgs)
			}
		})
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
