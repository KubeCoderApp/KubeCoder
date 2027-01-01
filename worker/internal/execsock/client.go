package execsock

import (
	"fmt"
	"net"
	"os"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
)

// Command is one command to run in a daemon-bearing container. Stdin, Stdout and Stderr are the
// caller's OWN files, passed to the daemon as descriptors and handed to the child unchanged — which
// is why stdout and stderr stay separate streams and why nothing has to relay bytes. They are
// required unless TTY is set, in which case the daemon opens the pty itself and the caller passes
// none.
type Command struct {
	Argv    []string
	Dir     string
	Env     []string
	TTY     bool
	Rows    uint16
	Cols    uint16
	Sandbox *sandbox.Scope

	Stdin  *os.File
	Stdout *os.File
	Stderr *os.File

	// StartDeadline bounds the wait for the daemon's started reply and nothing else. In front of a
	// serialized daemon that wait is a QUEUE wait, which a caller must be able to give up on; the
	// deadline is cleared the moment the command is running, so the command itself is never bounded
	// by it. The zero value waits forever, which is what every `cexec` call does.
	//
	// Expiry closes the connection, which is what the daemon reads as the client going away. The
	// error it surfaces wraps os.ErrDeadlineExceeded, so a caller can tell the queue wait apart from
	// a transport failure.
	StartDeadline time.Time
}

// Session is one running command: the connection that owns it plus, for a terminal command, the pty
// master the daemon handed back.
type Session struct {
	conn *net.UnixConn
	pty  *os.File
}

// Start dials the exec socket at path once and starts cmd there, as StartOn does.
func Start(path string, cmd Command) (*Session, error) {
	c, err := net.Dial("unix", path)
	if err != nil {
		return nil, err
	}
	return StartOn(c.(*net.UnixConn), cmd)
}

// StartOn starts cmd over conn, a connection already dialled to an exec socket, and owns conn from
// the call on: every failure closes it. It returns a *Failure when the daemon refused the request or
// could not start the command, and any other error when the socket transport itself failed.
//
// The returned Session owns the connection: closing it is what tells the daemon to kill the
// command's process group.
func StartOn(conn *net.UnixConn, cmd Command) (*Session, error) {
	var fds []int
	if !cmd.TTY {
		if cmd.Stdin == nil || cmd.Stdout == nil || cmd.Stderr == nil {
			_ = conn.Close()
			return nil, fmt.Errorf("a command without a terminal must pass stdin, stdout and stderr")
		}
		fds = []int{int(cmd.Stdin.Fd()), int(cmd.Stdout.Fd()), int(cmd.Stderr.Fd())}
	}
	req := Request{Argv: cmd.Argv, Dir: cmd.Dir, Env: cmd.Env, TTY: cmd.TTY, Rows: cmd.Rows, Cols: cmd.Cols, Sandbox: cmd.Sandbox}
	if err := writeFrame(conn, req, fds); err != nil {
		_ = conn.Close()
		return nil, err
	}

	if !cmd.StartDeadline.IsZero() {
		if err := conn.SetReadDeadline(cmd.StartDeadline); err != nil {
			_ = conn.Close()
			return nil, err
		}
	}
	var rep Reply
	got, err := readFrame(conn, &rep)
	if err != nil {
		_ = conn.Close()
		return nil, err
	}
	switch rep.Kind {
	case ReplyStarted:
		if len(got) != ptyCount(cmd.TTY) {
			closeFDs(got)
			_ = conn.Close()
			return nil, fmt.Errorf("exec daemon sent %d descriptors with the started reply, want %d", len(got), ptyCount(cmd.TTY))
		}
		// Clearing the deadline is what keeps Wait unbounded: a running command has no timeout, and a
		// build deliberately has none either — the client's own lifetime is what bounds it.
		if err := conn.SetReadDeadline(time.Time{}); err != nil {
			_ = conn.Close()
			return nil, err
		}
		s := &Session{conn: conn}
		if cmd.TTY {
			s.pty = os.NewFile(uintptr(got[0]), "execsock-pty")
		}
		return s, nil
	case ReplyFailed:
		closeFDs(got)
		_ = conn.Close()
		return nil, &Failure{Reason: rep.Reason, Message: rep.Error}
	default:
		closeFDs(got)
		_ = conn.Close()
		return nil, fmt.Errorf("exec daemon sent %q before the command started", rep.Kind)
	}
}

// ptyCount is how many descriptors the started reply carries: the pty master for a terminal
// command, nothing otherwise.
func ptyCount(tty bool) int {
	if tty {
		return 1
	}
	return 0
}

// PTY is the pty master for a terminal command, and nil otherwise. The caller copies between it and
// its own terminal, and a resize is a local ioctl on it — there is no resize channel on the socket.
func (s *Session) PTY() *os.File { return s.pty }

// Wait blocks until the command ends and returns its final status. A read failure here is a socket
// transport failure, not a command result.
func (s *Session) Wait() (Status, error) {
	var rep Reply
	got, err := readFrame(s.conn, &rep)
	closeFDs(got)
	if err != nil {
		return Status{}, err
	}
	if rep.Kind != ReplyExited {
		return Status{}, fmt.Errorf("exec daemon sent %q, want the command's final status", rep.Kind)
	}
	return Status{Signaled: rep.Signaled, Signal: rep.Signal, Code: rep.Code}, nil
}

// Close ends the session: it closes the pty it was handed, if any, and then the connection — and a
// connection closed before the command ended is what makes the daemon kill the command's process
// group.
func (s *Session) Close() error {
	if s.pty != nil {
		_ = s.pty.Close()
	}
	return s.conn.Close()
}
