package sandbox

import (
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"syscall"

	"golang.org/x/sys/unix"
)

// InitName is the argv[0] the box's init runs under; dispatch selects the mode on it (D125). No
// symlink carries it: Start composes it.
const InitName = "sandboxinit"

// exitBoxFailed is the init's exit code when the command never ran.
const exitBoxFailed = 125

// BoxError is a box that could not be built. The command it was to run never ran.
type BoxError struct {
	msg string
}

func (e *BoxError) Error() string { return "sandbox: " + e.msg }

// Start starts cmd inside a box holding scope, in place of cmd.Start: once it returns nil, the
// command is running in a fresh user and mount namespace, as the caller's uid with no capabilities,
// its working directory cmd.Dir (the caller's when empty) entered after the mounts were laid. The
// box's init execs the command in its own process, so cmd.Process is the command itself — signals,
// kill and Wait act on it exactly as unboxed. Any failure before the command runs is a *BoxError,
// and the init is reaped before it returns; cmd.Err is returned as cmd.Start would. Start rewrites
// cmd's Path, Args, Dir, ExtraFiles and SysProcAttr to start the init.
func Start(cmd *exec.Cmd, scope Scope) error {
	if cmd.Err != nil {
		return cmd.Err
	}
	status, err := prepare(cmd, scope, os.Getuid(), os.Getgid())
	if err != nil {
		return err
	}
	err = cmd.Start()
	// The init holds the write end now; ours must go, or the read below never sees EOF.
	_ = cmd.ExtraFiles[len(cmd.ExtraFiles)-1].Close()
	if err != nil {
		_ = status.Close()
		return &BoxError{"start the box: " + err.Error()}
	}
	// EOF with nothing written is the init's exec of the command closing its close-on-exec end.
	failure, err := io.ReadAll(status)
	_ = status.Close()
	if err == nil && len(failure) == 0 {
		return nil
	}
	if err != nil {
		_ = cmd.Process.Kill()
		failure = []byte("read the box's status: " + err.Error())
	}
	_ = cmd.Wait()
	return &BoxError{string(failure)}
}

// prepare rewrites cmd to start the box's init in a fresh user and mount namespace that maps the
// caller's uid and gid to themselves, holding CAP_SYS_ADMIN in it across that exec, and returns the
// read end of the status pipe whose write end it appends to cmd.ExtraFiles. The caller's SysProcAttr
// fields stay as they were.
func prepare(cmd *exec.Cmd, scope Scope, uid, gid int) (*os.File, error) {
	if err := scope.Validate(); err != nil {
		return nil, &BoxError{err.Error()}
	}
	if uid == 0 {
		return nil, &BoxError{"the box runs its command as its caller's uid, and the caller is root"}
	}
	self, err := os.Executable()
	if err != nil {
		return nil, &BoxError{"locate the worker binary: " + err.Error()}
	}
	dir, err := filepath.Abs(cmd.Dir)
	if err != nil {
		return nil, &BoxError{"resolve the working directory: " + err.Error()}
	}
	argv := cmd.Args
	if len(argv) == 0 {
		argv = []string{cmd.Path}
	}
	r, w, err := os.Pipe()
	if err != nil {
		return nil, &BoxError{"open the status pipe: " + err.Error()}
	}

	cmd.ExtraFiles = append(cmd.ExtraFiles, w)
	cmd.Args = initArgv(2+len(cmd.ExtraFiles), scope, dir, cmd.Path, argv)
	cmd.Path = self
	// The init enters dir itself, after the mounts: a directory entered before a bind is laid over
	// it stays on the mount beneath.
	cmd.Dir = ""

	attr := cmd.SysProcAttr
	if attr == nil {
		attr = &syscall.SysProcAttr{}
		cmd.SysProcAttr = attr
	}
	attr.Cloneflags |= syscall.CLONE_NEWUSER | syscall.CLONE_NEWNS
	attr.UidMappings = []syscall.SysProcIDMap{{ContainerID: uid, HostID: uid, Size: 1}}
	attr.GidMappings = []syscall.SysProcIDMap{{ContainerID: gid, HostID: gid, Size: 1}}
	attr.GidMappingsEnableSetgroups = false
	attr.AmbientCaps = []uintptr{unix.CAP_SYS_ADMIN}
	return r, nil
}

// initArgv is the init's command line: its flags, then `--`, then the command's executable path and
// its argv.
func initArgv(statusFD int, scope Scope, dir, path string, argv []string) []string {
	out := []string{InitName, "--status-fd=" + strconv.Itoa(statusFD)}
	for _, root := range scope.Writable {
		out = append(out, "--rw="+root)
	}
	for _, root := range scope.ReadOnly {
		out = append(out, "--ro="+root)
	}
	out = append(out, "--dir="+dir, "--", path)
	return append(out, argv...)
}
