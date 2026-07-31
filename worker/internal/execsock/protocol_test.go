package execsock

import (
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"golang.org/x/sys/unix"
)

// connPair returns the two ends of a real unix stream connection — the framing is exercised over
// the same socket type the daemon serves, not over a pipe.
func connPair(t *testing.T) (client, server *net.UnixConn) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "frame.sock")
	ln, err := net.Listen("unix", path)
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer func() { _ = ln.Close() }()

	type accepted struct {
		conn *net.UnixConn
		err  error
	}
	ch := make(chan accepted, 1)
	go func() {
		c, err := ln.(*net.UnixListener).AcceptUnix()
		ch <- accepted{c, err}
	}()
	c, err := net.Dial("unix", path)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	got := <-ch
	if got.err != nil {
		t.Fatalf("accept: %v", got.err)
	}
	t.Cleanup(func() {
		_ = c.Close()
		_ = got.conn.Close()
	})
	return c.(*net.UnixConn), got.conn
}

// A frame carries its message and its descriptors together, and the descriptor that arrives is a
// working copy of the sender's — writing to it reaches the sender's pipe.
func TestFrameCarriesItsDescriptors(t *testing.T) {
	client, server := connPair(t)

	r, w, err := os.Pipe()
	if err != nil {
		t.Fatalf("pipe: %v", err)
	}
	defer func() { _ = r.Close() }()

	want := Request{Argv: []string{"sh", "-c", "echo hi"}, Dir: "/work", Env: []string{"A=1"}, Rows: 24, Cols: 80}
	if err := writeFrame(client, want, []int{int(w.Fd())}); err != nil {
		t.Fatalf("writeFrame: %v", err)
	}
	_ = w.Close()

	var got Request
	fds, err := readFrame(server, &got)
	if err != nil {
		t.Fatalf("readFrame: %v", err)
	}
	defer closeFDs(fds)

	if len(fds) != 1 {
		t.Fatalf("received %d descriptors, want 1", len(fds))
	}
	if got.Dir != want.Dir || strings.Join(got.Argv, " ") != strings.Join(want.Argv, " ") || got.Rows != want.Rows {
		t.Errorf("received %+v, want %+v", got, want)
	}

	received := os.NewFile(uintptr(fds[0]), "received")
	if _, err := received.WriteString("through the passed descriptor"); err != nil {
		t.Fatalf("write to the received descriptor: %v", err)
	}
	buf := make([]byte, 64)
	n, err := r.Read(buf)
	if err != nil {
		t.Fatalf("read the sender's pipe: %v", err)
	}
	if string(buf[:n]) != "through the passed descriptor" {
		t.Errorf("pipe got %q, want the bytes written to the received descriptor", buf[:n])
	}
}

// A received descriptor is marked close-on-exec on arrival. Without that, a descriptor received for
// one command leaks into every child the daemon forks for a concurrent one — which is exactly what
// silently breaks end-of-input propagation.
func TestReceivedDescriptorsAreCloseOnExec(t *testing.T) {
	client, server := connPair(t)

	null, err := os.OpenFile(os.DevNull, os.O_RDWR, 0)
	if err != nil {
		t.Fatalf("open %s: %v", os.DevNull, err)
	}
	defer func() { _ = null.Close() }()

	if err := writeFrame(client, Request{Argv: []string{"true"}}, []int{int(null.Fd())}); err != nil {
		t.Fatalf("writeFrame: %v", err)
	}
	var got Request
	fds, err := readFrame(server, &got)
	if err != nil {
		t.Fatalf("readFrame: %v", err)
	}
	defer closeFDs(fds)

	flags, err := unix.FcntlInt(uintptr(fds[0]), unix.F_GETFD, 0)
	if err != nil {
		t.Fatalf("F_GETFD: %v", err)
	}
	if flags&unix.FD_CLOEXEC == 0 {
		t.Error("a received descriptor is not close-on-exec; it would leak into every concurrent command's child")
	}
}

// A message carrying more descriptors than the receive buffer holds is rejected — and the ones the
// kernel did install on the way in are closed. The kernel installs as many as fit and drops only the
// remainder, so a rejection that returns without closing leaks them; the daemon never exits, so that
// leak is monotonic and ends at RLIMIT_NOFILE with the container's whole exec surface dead.
func TestFrameRejectingTooManyDescriptorsClosesTheOnesThatArrived(t *testing.T) {
	client, server := connPair(t)

	null, err := os.OpenFile(os.DevNull, os.O_RDWR, 0)
	if err != nil {
		t.Fatalf("open %s: %v", os.DevNull, err)
	}
	defer func() { _ = null.Close() }()

	fds := make([]int, 2*maxFDs)
	for i := range fds {
		fds[i] = int(null.Fd())
	}

	before := openFDCount(t)
	if err := writeFrame(client, Request{Argv: []string{"true"}}, fds); err != nil {
		t.Fatalf("writeFrame: %v", err)
	}
	var got Request
	received, err := readFrame(server, &got)
	closeFDs(received)
	if err == nil {
		t.Fatal("readFrame accepted a message carrying more descriptors than the protocol allows")
	}
	if after := openFDCount(t); after > before {
		t.Errorf("the rejected message left %d descriptors open in this process", after-before)
	}
}

// openFDCount counts this process's open descriptors. Daemon and client share one process in these
// tests, so a descriptor the kernel installed and nobody closed shows up here.
func openFDCount(t *testing.T) int {
	t.Helper()
	entries, err := os.ReadDir("/proc/self/fd")
	if err != nil {
		t.Fatalf("read /proc/self/fd: %v", err)
	}
	return len(entries)
}

// A payload larger than one socket write round-trips intact: the rights ride with the first byte and
// the remainder is an ordinary write, so the reader must not assume one message is one read.
func TestFrameSurvivesAPayloadLargerThanTheSocketBuffer(t *testing.T) {
	client, server := connPair(t)

	body := strings.Repeat("x", 512*1024)
	go func() {
		_ = writeFrame(client, Request{Argv: []string{"sh", "-c", body}}, nil)
	}()

	var got Request
	fds, err := readFrame(server, &got)
	closeFDs(fds)
	if err != nil {
		t.Fatalf("readFrame: %v", err)
	}
	if len(got.Argv) != 3 || got.Argv[2] != body {
		t.Errorf("the large payload did not round-trip intact (got %d argv elements, body length %d)",
			len(got.Argv), len(got.Argv[len(got.Argv)-1]))
	}
}

// A message past the frame limit is refused rather than sent, so a corrupt length header can never
// turn into an enormous allocation on the far side.
func TestFrameRefusesAnOversizedMessage(t *testing.T) {
	client, _ := connPair(t)
	if err := writeFrame(client, Request{Argv: []string{strings.Repeat("x", maxFrame+1)}}, nil); err == nil {
		t.Error("writeFrame accepted a message over the frame limit, want an error")
	}
}

// layerEnv is the rule the whole transport rests on: the request is a LAYER, so a name the container
// sets and the request does not survives untouched, a name both set is replaced in place (keeping its
// position, so nothing is duplicated), and a name only the request sets is appended.
func TestLayerEnvLayersRatherThanReplaces(t *testing.T) {
	base := []string{"PATH=/usr/bin", "HOME=/home/tool", "KUBECODER_ENV_ID=env-1"}
	over := []string{"HOME=/home/dev", "GH_TOKEN=secret"}

	got := layerEnv(base, over)
	want := []string{"PATH=/usr/bin", "HOME=/home/dev", "KUBECODER_ENV_ID=env-1", "GH_TOKEN=secret"}
	if len(got) != len(want) {
		t.Fatalf("layerEnv produced %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Errorf("layerEnv[%d] = %q, want %q", i, got[i], want[i])
		}
	}
}

// The base is never mutated: layerEnv works on a copy, so the daemon's own environment survives one
// command applying its own values.
func TestLayerEnvLeavesTheContainerEnvironmentAlone(t *testing.T) {
	base := []string{"HOME=/home/tool"}
	layerEnv(base, []string{"HOME=/home/dev"})
	if base[0] != "HOME=/home/tool" {
		t.Errorf("layerEnv mutated the daemon's own environment: %q", base[0])
	}
}
