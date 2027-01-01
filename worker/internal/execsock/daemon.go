package execsock

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"syscall"

	"golang.org/x/sys/unix"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
)

// socketMode is what the daemon chmods its socket to after binding. Connecting to a unix socket
// needs WRITE permission on it, and the isolated build tool's daemon runs as root while its client
// is uid 1000 — a root-created socket under the default umask grants the group none, so the mode is
// set explicitly rather than inherited from whatever umask the container started with. Setting the
// umask instead would be wrong: children of this daemon inherit it and would create their build
// output with it. World-writable is the honest expression of the design's own policy — the socket
// exists only where its volume is mounted, and filesystem reachability is the whole boundary; there
// is no peer-credential check, token or uid gate on it.
const socketMode = 0o666

// RunDaemon is the `cexecd` invocation name's arm (D125): it binds the exec socket named by args
// and serves it until SIGTERM/SIGINT. Serving is what holds the tool container open — the daemon IS
// the container's foreground process, which is what retires the keep-alive it replaces.
//
// It reaps its own children and nothing else: the env pod shares one PID namespace across every
// container (D117), so this process is never pid 1 and an orphan is the infrastructure container's
// to collect. The build daemon is the exception: it adopts what its builds orphan (leftovers).
func RunDaemon(args []string) error {
	if len(args) != 1 {
		return fmt.Errorf("usage: cexecd <socket-path> (got %d arguments)", len(args))
	}
	srv, err := Listen(args[0])
	if err != nil {
		return err
	}

	slog.Info("exec daemon serving", "socket", args[0])
	return serveUntilSignal(srv)
}

// serveUntilSignal serves srv until SIGTERM/SIGINT closes it, which is how both daemon arms end:
// closing the listener stops the accept loop and Serve returns once every in-flight command has
// finished.
func serveUntilSignal(srv *Server) error {
	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)
	defer signal.Stop(sig)
	served := make(chan struct{})
	defer close(served)
	go func() {
		select {
		case <-sig:
			_ = srv.Close()
		case <-served:
		}
	}()

	return srv.Serve()
}

// Server is one container's exec socket.
type Server struct {
	ln *net.UnixListener
	wg sync.WaitGroup
	// builder is nil for the `cexecd` daemon every tool sidecar runs, and set for the `kanikod`
	// builder: the one mode in which a request is not a command of the client's choosing.
	builder *Builder
	// binDir is the directory this daemon's own executable lives in — /opt/kubecoder/bin in an env
	// pod, where the worker ImageVolume is mounted. It leads the PATH of every command the `cexecd`
	// arm starts, which is what makes `cexec` resolve by name inside a tool sidecar.
	binDir string
}

// executable is the os.Executable seam (overridable in tests) the daemon derives its own bin
// directory from. It is the only seam in this file.
var executable = os.Executable

// Option configures a Server at bind time.
type Option func(*Server)

// Listen binds the exec socket at path. Binding is unlink-then-bind: a container restart leaves the
// previous socket file behind in a volume that outlives it, so the daemon has to claim its path
// rather than fail on it.
//
// The mode is set after the bind, which leaves a window in which the socket exists unconnectable.
// That window is at daemon startup, before the container is running anything a client can reach it
// through, and the alternative (a process-wide umask) would follow every command the daemon later
// spawns.
func Listen(path string, opts ...Option) (*Server, error) {
	// os.Executable resolves /proc/self/exe, so the `cexecd` symlink and the `worker` binary it
	// points at both answer with the directory that holds the two.
	exe, err := executable()
	if err != nil {
		return nil, fmt.Errorf("locate the exec daemon's own executable: %w", err)
	}
	if err := os.Remove(path); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return nil, fmt.Errorf("remove stale exec socket %s: %w", path, err)
	}
	ln, err := net.Listen("unix", path)
	if err != nil {
		return nil, err
	}
	if err := os.Chmod(path, socketMode); err != nil {
		_ = ln.Close()
		return nil, fmt.Errorf("set exec socket mode: %w", err)
	}
	srv := &Server{ln: ln.(*net.UnixListener), binDir: filepath.Dir(exe)}
	for _, opt := range opts {
		opt(srv)
	}
	return srv, nil
}

// Serve accepts connections until Close, serving each on its own goroutine, and returns once every
// in-flight command has finished. A daemon that outlives one client goes back to accepting.
func (s *Server) Serve() error {
	for {
		c, err := s.ln.AcceptUnix()
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				break
			}
			return err
		}
		s.wg.Add(1)
		go func() {
			defer s.wg.Done()
			s.serveConn(c)
		}()
	}
	s.wg.Wait()
	return nil
}

// Close stops accepting. Go's unix listener removes the socket file as it closes.
func (s *Server) Close() error { return s.ln.Close() }

// serveConn runs the one command a connection carries, from the request through to the final status.
func (s *Server) serveConn(c *net.UnixConn) {
	defer func() { _ = c.Close() }()

	var req Request
	fds, err := readFrame(c, &req)
	if err != nil {
		// The client vanished or spoke nonsense before the command existed; there is nobody left to
		// tell about a read failure, and nothing was started.
		slog.Warn("exec request could not be read", "error", err)
		return
	}

	if s.builder != nil {
		// The build slot is held for the whole build, not just its setup: the sweep and the executor
		// share one directory, so the next build cannot begin until this one has ended and what it left
		// running is gone.
		s.builder.acquire()
		defer s.builder.release()
	}

	// The client disconnecting ends the command, and ctx with it. Nothing is sent after the request,
	// so this read exists only to observe the connection ending; anything that does arrive is
	// discarded. It starts before a build's prepare, because the reset in there runs inside the build
	// slot: a client whose --timeout gave up on it has to take that reset down with it, or a reset
	// that never returns holds the slot for the life of the container.
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() {
		defer cancel()
		buf := make([]byte, 64)
		for {
			if _, err := c.Read(buf); err != nil {
				return
			}
		}
	}()

	if s.builder != nil {
		fail := s.builder.prepare(ctx, &req)
		if ctx.Err() != nil {
			closeFDs(fds)
			slog.Info("build client disconnected before its build started; not building")
			return
		}
		if fail != nil {
			closeFDs(fds)
			slog.Warn("build request refused", "reason", fail.Reason, "error", fail.Message)
			if err := writeFrame(c, Reply{Kind: ReplyFailed, Reason: fail.Reason, Error: fail.Message}, nil); err != nil {
				slog.Warn("exec failure reply could not be sent", "error", err)
			}
			return
		}
	}

	proc, fail := s.startProcess(req, fds)
	if fail != nil {
		slog.Warn("exec command did not start", "reason", fail.Reason, "error", fail.Message)
		if err := writeFrame(c, Reply{Kind: ReplyFailed, Reason: fail.Reason, Error: fail.Message}, nil); err != nil {
			slog.Warn("exec failure reply could not be sent", "error", err)
		}
		return
	}

	// finish follows every wait for the command below, and comes before its status goes out.
	finish := func() {
		if s.builder != nil {
			s.builder.finish(ctx, proc.stderr)
		}
	}

	// The argv is deliberately NOT logged: it carries the caller's command body, which for the `-s`
	// script form is an arbitrary script. The executable, the working directory and the outcome are
	// what the daemon has to say about a command.
	slog.Info("exec command started", "argv0", req.Argv[0], "dir", req.Dir, "tty", req.TTY, "sandboxed", req.Sandbox != nil && s.builder == nil, "pid", proc.cmd.Process.Pid)

	var startFDs []int
	if proc.master != nil {
		startFDs = []int{int(proc.master.Fd())}
	}
	sendErr := writeFrame(c, Reply{Kind: ReplyStarted}, startFDs)
	if proc.master != nil {
		// The daemon must not keep a copy of a stream it has handed on: a retained master keeps the
		// pty open after the child exits, so the client's read never ends.
		_ = proc.master.Close()
	}
	if sendErr != nil {
		slog.Warn("exec started reply could not be sent", "error", sendErr)
		killGroup(proc.cmd.Process.Pid)
		_ = proc.cmd.Wait()
		finish()
		return
	}

	exited := make(chan struct{})
	go func() {
		defer close(exited)
		_ = proc.cmd.Wait()
	}()

	select {
	case <-exited:
		st := status(proc.cmd.ProcessState)
		slog.Info("exec command finished", "pid", proc.cmd.Process.Pid, "signaled", st.Signaled, "signal", st.Signal, "code", st.Code)
		finish()
		rep := Reply{Kind: ReplyExited, Signaled: st.Signaled, Signal: st.Signal, Code: st.Code}
		if err := writeFrame(c, rep, nil); err != nil {
			slog.Warn("exec status reply could not be sent", "error", err)
		}
	case <-ctx.Done():
		slog.Info("exec client disconnected; killing the command's process group", "pid", proc.cmd.Process.Pid)
		killGroup(proc.cmd.Process.Pid)
		<-exited
		finish()
	}
}

// process is a started command plus, for a terminal command, the daemon's copy of the pty master
// until it has been handed to the client, and, for a build, its copy of the client's stderr until
// Builder.finish has had its say there.
type process struct {
	cmd    *exec.Cmd
	master *os.File
	stderr *os.File
}

// failure is a ReplyFailed in the making: what went wrong, and which class it belongs to.
type failure struct {
	Reason  FailReason
	Message string
}

func failf(reason FailReason, format string, args ...any) *failure {
	return &failure{Reason: reason, Message: fmt.Sprintf(format, args...)}
}

// startProcess starts the request's command in this container. It takes ownership of fds: every
// return path has closed the daemon's copy of each one, because a retained duplicate of a stream
// handed to the child is what silently breaks end-of-input propagation. The one it keeps is a started
// build's stderr, which Builder.finish closes before the client hears the build's status.
//
// The child is given a process group of its own — through Setsid for a terminal command, which also
// makes it the session leader that can claim the pty, and through Setpgid otherwise — so that
// killing it on a client disconnect reaches its descendants and not just the shell.
//
// A request carrying a sandbox scope runs its command inside the box, or not at all; the builder
// arm ignores the scope.
func (s *Server) startProcess(req Request, fds []int) (*process, *failure) {
	files := make([]*os.File, len(fds))
	for i, fd := range fds {
		files[i] = os.NewFile(uintptr(fd), fmt.Sprintf("execsock-fd-%d", i))
	}
	defer func() {
		for _, f := range files {
			_ = f.Close()
		}
	}()

	if len(req.Argv) == 0 {
		return nil, failf(FailSetup, "exec request carries no command")
	}
	for _, kv := range req.Env {
		if !strings.Contains(kv, "=") {
			return nil, failf(FailSetup, "exec request carries a malformed environment entry %q", kv)
		}
	}
	if req.TTY && len(files) != 0 {
		return nil, failf(FailSetup, "exec request asked for a terminal and passed %d descriptors; a terminal request passes none", len(files))
	}
	if !req.TTY && len(files) != 3 {
		return nil, failf(FailSetup, "exec request passed %d descriptors; a request without a terminal passes stdin, stdout and stderr", len(files))
	}
	var scope *sandbox.Scope
	if req.Sandbox != nil && s.builder == nil {
		// Validated before the roots are filtered: a relative root this container has nothing at
		// would otherwise be dropped instead of refused.
		if err := req.Sandbox.Validate(); err != nil {
			return nil, failf(FailSetup, "exec request carries an invalid sandbox scope: %s", err)
		}
		in := inContainer(*req.Sandbox)
		scope = &in
	}

	// The executable is resolved against the DAEMON's own PATH, which is the tool image's: the
	// request's environment is a layer over the container's, and PATH is denylisted from the mirror
	// precisely so the image's own value wins.
	cmd := exec.Command(req.Argv[0], req.Argv[1:]...)
	cmd.Dir = req.Dir
	cmd.Env = s.commandEnv(req, scope != nil)

	if !req.TTY {
		cmd.Stdin, cmd.Stdout, cmd.Stderr = files[0], files[1], files[2]
		cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
		if s.builder != nil {
			if err := s.builder.left.start(cmd); err != nil {
				return nil, failf(FailStart, "%s", err)
			}
			stderr := files[2]
			files = files[:2]
			return &process{cmd: cmd, stderr: stderr}, nil
		}
		if fail := start(cmd, scope); fail != nil {
			return nil, fail
		}
		return &process{cmd: cmd}, nil
	}

	master, slave, err := openPTY()
	if err != nil {
		return nil, failf(FailSetup, "%s", err)
	}
	defer func() { _ = slave.Close() }()
	if err := setWinsize(master, req.Rows, req.Cols); err != nil {
		_ = master.Close()
		return nil, failf(FailSetup, "%s", err)
	}
	// The child sees a real terminal on all three streams, so stderr is merged onto it exactly as a
	// remote pty merged it before. Ctty is the descriptor number in the CHILD, after os/exec has
	// duplicated the slave onto 0, 1 and 2.
	cmd.Stdin, cmd.Stdout, cmd.Stderr = slave, slave, slave
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true, Setctty: true, Ctty: 0}
	if fail := start(cmd, scope); fail != nil {
		_ = master.Close()
		return nil, fail
	}
	return &process{cmd: cmd, master: master}, nil
}

// start starts cmd, inside a box holding scope when scope is set. A box that cannot be built is the
// daemon refusing the request (FailSetup), and the command never ran; anything else is the command
// failing to start (FailStart). A boxed command's working directory is checked first, so a missing
// one keeps the start class it has unboxed rather than failing as the box's own step.
func start(cmd *exec.Cmd, scope *sandbox.Scope) *failure {
	if scope == nil {
		if err := cmd.Start(); err != nil {
			return failf(FailStart, "%s", err)
		}
		return nil
	}
	if cmd.Dir != "" {
		info, err := os.Stat(cmd.Dir)
		if err != nil {
			return failf(FailStart, "%s", err)
		}
		if !info.IsDir() {
			return failf(FailStart, "%s is not a directory", cmd.Dir)
		}
	}
	err := sandbox.Start(cmd, *scope)
	var box *sandbox.BoxError
	switch {
	case errors.As(err, &box):
		return failf(FailSetup, "%s", err)
	case err != nil:
		return failf(FailStart, "%s", err)
	}
	return nil
}

// inContainer is scope with every root this container has nothing at left out: the scope was
// resolved in the dev container, and a tool sidecar mounts only part of what that container sees.
// A root with anything at its path stays, for the box to refuse when it is not that directory.
func inContainer(scope sandbox.Scope) sandbox.Scope {
	present := func(roots []string) []string {
		var out []string
		for _, root := range roots {
			if _, err := os.Lstat(root); errors.Is(err, fs.ErrNotExist) {
				continue
			}
			out = append(out, root)
		}
		return out
	}
	return sandbox.Scope{Writable: present(scope.Writable), ReadOnly: present(scope.ReadOnly)}
}

// commandEnv is a spawned command's environment: the request's layer over containerEnv. A boxed
// command also carries the request's scope as sandbox.ScopeEnvVar, which the mirror never forwards,
// so a `cexec` it issues boxes its own target too.
func (s *Server) commandEnv(req Request, boxed bool) []string {
	env := layerEnv(s.containerEnv(), req.Env)
	if !boxed {
		return env
	}
	// A Scope is two string slices; marshalling it cannot fail.
	b, _ := json.Marshal(*req.Sandbox)
	return layerEnv(env, []string{sandbox.ScopeEnvVar + "=" + string(b)})
}

// containerEnv is what a spawned command's environment starts from, before the request's own layer:
// this container's environment with the daemon's bin directory on the FRONT of PATH. The prepend is
// what makes `cexec` resolve by name inside a tool sidecar — the worker binary answers to that name
// through argv[0] (D125) — and it adds a directory rather than replacing the value, so the image's
// own PATH still resolves the image's own toolchain. It reaches the child alone: the request's
// argv[0] is resolved against the daemon's own process environment, which does not change.
//
// The builder arm is out: its request is not a caller's command but a build of the daemon's own
// composition.
func (s *Server) containerEnv() []string {
	env := os.Environ()
	if s.builder != nil {
		return env
	}
	for i, kv := range env {
		if name, value, ok := strings.Cut(kv, "="); ok && name == "PATH" {
			env[i] = "PATH=" + s.binDir + string(os.PathListSeparator) + value
			return env
		}
	}
	return append(env, "PATH="+s.binDir)
}

// layerEnv applies the request's "K=V" pairs OVER the daemon's own container environment: a name
// the container already sets is replaced in place, a new one is appended, and everything else is
// carried through untouched. This is the rule the whole transport rests on — `cexec` sends a
// deliberate subset and cannot know the container's own environment, so a daemon that replaced it
// would strip the target's native PATH, its kubelet-set KUBECODER_* block and every image- or
// catalog-declared variable.
func layerEnv(base, over []string) []string {
	out := make([]string, len(base))
	copy(out, base)
	at := make(map[string]int, len(base))
	for i, kv := range base {
		if name, _, ok := strings.Cut(kv, "="); ok {
			at[name] = i
		}
	}
	for _, kv := range over {
		name, _, _ := strings.Cut(kv, "=")
		if i, ok := at[name]; ok {
			out[i] = kv
			continue
		}
		at[name] = len(out)
		out = append(out, kv)
	}
	return out
}

// killGroup kills the command's whole process group, which is what a client disconnect means. The
// child leads its own group, so the negated pid addresses it and its descendants. A kill that finds
// nothing is the ordinary race of a command that exited between the select and the signal.
func killGroup(pid int) {
	_ = unix.Kill(-pid, unix.SIGKILL)
}

// status reads the command's final disposition off its wait status: a signal-killed command reports
// the signal, anything else its exit code.
func status(st *os.ProcessState) Status {
	if ws, ok := st.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
		return Status{Signaled: true, Signal: int(ws.Signal())}
	}
	return Status{Code: st.ExitCode()}
}
