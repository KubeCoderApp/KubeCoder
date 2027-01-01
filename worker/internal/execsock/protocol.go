// Package execsock is the exec-socket transport `cexec` runs over: the in-pod exec **daemon** (the
// server half — one per daemon-bearing tool container, reached by the `cexecd` invocation name,
// D125) and the client half that dials it. It replaces the Kubernetes pods/exec transport, so no
// part of it touches the API server; the daemon originates nothing at all and only answers its
// socket.
//
// One connection carries one command. The client sends a single request — the argv, the working
// directory, the environment variables to apply and whether the command wants a terminal — and the
// connection then belongs to that command until it ends. There is no session, no reattach and no
// multiplexing.
//
// Two properties of the exchange are load-bearing and easy to break:
//
//   - **Stdio never traverses the socket.** Without a terminal the client passes its OWN stdin,
//     stdout and stderr as descriptors (SCM_RIGHTS) and the daemon hands them to the child
//     unchanged; with a terminal the daemon opens the pty pair and passes the MASTER back, so a
//     resize is a local ioctl on the client side. The socket carries only the request, the reply
//     and the final status. A descriptor can only ride with a message carrying at least one byte of
//     ordinary data, which the 4-byte length header guarantees.
//   - **The request's environment LAYERS OVER the daemon's own container environment; it never
//     replaces it.** `cexec` sends a deliberate subset (PATH is denylisted precisely so the tool
//     image's own login-shell PATH wins) and cannot know the whole environment: the KUBECODER_*
//     block and image/catalog vars reach the container natively. A daemon that handed the child only
//     the request's variables would strand `cexec frontend npm run build` with no way to resolve
//     npm at all, and strip every tool sidecar's self-action token.
//
// Client and daemon are the same binary from the same mounted image (D121), so a pod can never hold
// two versions of this protocol and there is nothing to negotiate: a message the receiver does not
// understand is a loud failure, not a compatibility branch.
package execsock

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"

	"golang.org/x/sys/unix"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
)

// Request is the one message a client sends after connecting. Argv is the command to run (cexec
// always assembles `bash -lc <body>`), Dir the working directory it starts in, and Env the
// "K=V" pairs applied NATIVELY over the daemon's own container environment — never rendered into
// shell text, which is the whole point of the transport: no mirrored value reaches the tool
// process's argv or /proc/<pid>/cmdline.
//
// The descriptors that ride with the request are positional and their count is fixed by TTY: with
// no terminal exactly three (stdin, stdout, stderr, in that order); with a terminal none at all,
// because the daemon opens the pty itself and passes the master back.
//
// Sandbox is the write scope of the boxed session the client runs in, absent outside one: the
// `cexecd` daemon runs the command inside it, and the image builder's daemon ignores it.
type Request struct {
	Argv    []string       `json:"argv"`
	Dir     string         `json:"dir"`
	Env     []string       `json:"env"`
	TTY     bool           `json:"tty"`
	Rows    uint16         `json:"rows"`
	Cols    uint16         `json:"cols"`
	Sandbox *sandbox.Scope `json:"sandbox,omitempty"`
}

// ReplyKind discriminates the three outcomes the caller must be able to tell apart.
type ReplyKind string

const (
	// ReplyStarted says the command is running. When a terminal was requested the pty master
	// descriptor rides with this message.
	ReplyStarted ReplyKind = "started"
	// ReplyExited is the final status: either an exit code or the signal that killed the command.
	ReplyExited ReplyKind = "exited"
	// ReplyFailed says the daemon could not start the command at all, and names what went wrong.
	ReplyFailed ReplyKind = "failed"
)

// FailReason splits ReplyFailed into the two classes the client maps to DIFFERENT exit codes. The
// split exists because a working directory that does not exist in the target must keep the exit
// class it has today: under the old transport the cwd travelled as a `cd '<t>' && …` clause and a
// missing directory failed inside the remote shell as an ordinary remote command failure. Applied
// natively it is a spawn failure, and it must not be re-classed as cexec's own setup family.
type FailReason string

const (
	// FailSetup is the daemon refusing the request itself — a malformed request, the wrong
	// descriptor count, a pty it could not allocate, or a sandbox it could not build. cexec's setup
	// class.
	FailSetup FailReason = "setup"
	// FailStart is the command failing to start — a working directory that does not exist, an
	// unresolvable executable. The class a remote command failure belongs to, not cexec's setup class.
	FailStart FailReason = "start"
)

// Reply is every message the daemon sends. Kind selects which of the remaining fields carry meaning.
type Reply struct {
	Kind     ReplyKind  `json:"kind"`
	Reason   FailReason `json:"reason,omitempty"`
	Error    string     `json:"error,omitempty"`
	Signaled bool       `json:"signaled,omitempty"`
	Signal   int        `json:"signal,omitempty"`
	Code     int        `json:"code,omitempty"`
}

// Status is the command's final disposition: an exit code, or the signal that killed it.
type Status struct {
	Signaled bool
	Signal   int
	Code     int
}

// Failure is the error the client returns when the daemon replied ReplyFailed. Reason is what the
// caller maps its own exit code from.
type Failure struct {
	Reason  FailReason
	Message string
}

func (f *Failure) Error() string { return f.Message }

// maxFrame bounds one JSON message. The largest payload is a request carrying the whole mirrored
// environment plus a `-s` script body; a megabyte is far past anything real and keeps a corrupt
// length header from turning into an enormous allocation.
const maxFrame = 1 << 20

// maxFDs is the most descriptors any message in this protocol carries (stdin, stdout, stderr), and
// the receive buffer is sized for exactly that many. A sender that attaches more truncates the
// control message: the kernel installs the ones that fit and closes only the remainder, so the
// descriptors that did land are the receiver's to close before it rejects the message.
const maxFDs = 3

// writeFrame sends one JSON message as a 4-byte big-endian length header plus the payload, with fds
// attached as SCM_RIGHTS rights. The header is what makes the rights legal: a descriptor can only
// ride with a message carrying at least one byte of ordinary data.
func writeFrame(c *net.UnixConn, v any, fds []int) error {
	payload, err := json.Marshal(v)
	if err != nil {
		return err
	}
	if len(payload) > maxFrame {
		return fmt.Errorf("exec message is %d bytes, over the %d-byte limit", len(payload), maxFrame)
	}
	buf := make([]byte, 4+len(payload))
	binary.BigEndian.PutUint32(buf[:4], uint32(len(payload)))
	copy(buf[4:], payload)

	var oob []byte
	if len(fds) > 0 {
		oob = unix.UnixRights(fds...)
	}
	n, _, err := c.WriteMsgUnix(buf, oob, nil)
	if err != nil {
		return err
	}
	// A stream socket may accept fewer bytes than offered; the rights went with the first byte, so
	// the remainder is an ordinary write.
	if n < len(buf) {
		if _, err := c.Write(buf[n:]); err != nil {
			return err
		}
	}
	return nil
}

// readFrame reads one message written by writeFrame into v and returns the descriptors that rode
// with it, already marked close-on-exec. The header is read through recvmsg (rights are delivered
// with the first byte of the sender's message, so they arrive with it) and the payload with an
// ordinary read. Every error path closes the descriptors it received, so a rejected message never
// leaks one.
func readFrame(c *net.UnixConn, v any) ([]int, error) {
	hdr := make([]byte, 4)
	oob := make([]byte, unix.CmsgSpace(maxFDs*4))
	n, oobn, flags, err := readMsg(c, hdr, oob)
	if err != nil {
		return nil, err
	}
	fds, err := parseRights(oob[:oobn])
	if err != nil {
		return nil, err
	}
	if flags&unix.MSG_CTRUNC != 0 {
		closeFDs(fds)
		return nil, errors.New("exec message carried more descriptors than the protocol allows")
	}
	if n < len(hdr) {
		if _, err := io.ReadFull(c, hdr[n:]); err != nil {
			closeFDs(fds)
			return nil, err
		}
	}
	length := binary.BigEndian.Uint32(hdr)
	if length > maxFrame {
		closeFDs(fds)
		return nil, fmt.Errorf("exec message header claims %d bytes, over the %d-byte limit", length, maxFrame)
	}
	payload := make([]byte, length)
	if _, err := io.ReadFull(c, payload); err != nil {
		closeFDs(fds)
		return nil, err
	}
	if err := json.Unmarshal(payload, v); err != nil {
		closeFDs(fds)
		return nil, fmt.Errorf("malformed exec message: %w", err)
	}
	return fds, nil
}

// readMsg receives one message and its rights, asking the KERNEL to mark the descriptors
// close-on-exec as it installs them. net.UnixConn's ReadMsgUnix cannot pass MSG_CMSG_CLOEXEC, and
// setting the flag afterwards leaves a window in which a fork from another connection's goroutine
// inherits the descriptor — the daemon is the one place in the product where two unrelated commands
// fork out of one address space, so that window is real. Going through the raw connection keeps the
// runtime poller in charge of readiness: the callback asks to be re-run while the socket has nothing.
func readMsg(c *net.UnixConn, p, oob []byte) (n, oobn, flags int, err error) {
	rc, err := c.SyscallConn()
	if err != nil {
		return 0, 0, 0, err
	}
	var recvErr error
	ctlErr := rc.Read(func(fd uintptr) bool {
		n, oobn, flags, _, recvErr = unix.Recvmsg(int(fd), p, oob, unix.MSG_CMSG_CLOEXEC)
		return recvErr != unix.EAGAIN && recvErr != unix.EINTR
	})
	if ctlErr != nil {
		return 0, 0, 0, ctlErr
	}
	if recvErr != nil {
		return 0, 0, 0, recvErr
	}
	if n == 0 && oobn == 0 {
		return 0, 0, 0, io.EOF
	}
	return n, oobn, flags, nil
}

// parseRights extracts the descriptors from a received control-message buffer. They are already
// close-on-exec, because readMsg received them that way; without that mark a descriptor received for
// one command would leak into every child the daemon forks for a concurrent one, which is exactly
// what silently breaks end-of-input propagation. Anything other than SCM_RIGHTS is a protocol
// violation and fails loudly.
func parseRights(oob []byte) ([]int, error) {
	if len(oob) == 0 {
		return nil, nil
	}
	msgs, err := unix.ParseSocketControlMessage(oob)
	if err != nil {
		return nil, fmt.Errorf("malformed exec control message: %w", err)
	}
	var fds []int
	for i := range msgs {
		got, err := unix.ParseUnixRights(&msgs[i])
		if err != nil {
			closeFDs(fds)
			return nil, fmt.Errorf("exec message carried a non-descriptor control message: %w", err)
		}
		fds = append(fds, got...)
	}
	return fds, nil
}

// closeFDs closes every descriptor in fds. It is the disposal path for descriptors that arrived on
// a message the receiver is rejecting.
func closeFDs(fds []int) {
	for _, fd := range fds {
		_ = unix.Close(fd)
	}
}
