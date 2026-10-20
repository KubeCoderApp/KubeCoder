package sandbox

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"

	"golang.org/x/sys/unix"
)

// invocation is the init's parsed command line.
type invocation struct {
	statusFD int
	scope    Scope
	dir      string
	path     string
	argv     []string
}

// listFlag is a repeatable string flag.
type listFlag []string

func (l *listFlag) String() string { return strings.Join(*l, ",") }

func (l *listFlag) Set(v string) error {
	*l = append(*l, v)
	return nil
}

// parseInitArgs parses what initArgv composes, argv[0] excluded.
func parseInitArgs(args []string) (invocation, error) {
	inv := invocation{statusFD: -1}
	fs := flag.NewFlagSet(InitName, flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	fs.IntVar(&inv.statusFD, "status-fd", -1, "")
	fs.Var((*listFlag)(&inv.scope.Writable), "rw", "")
	fs.Var((*listFlag)(&inv.scope.ReadOnly), "ro", "")
	fs.StringVar(&inv.dir, "dir", "", "")
	if err := fs.Parse(args); err != nil {
		return invocation{}, err
	}
	if inv.statusFD < 0 {
		return invocation{}, errors.New("no --status-fd")
	}
	if !filepath.IsAbs(inv.dir) {
		return invocation{}, fmt.Errorf("--dir %q is not an absolute path", inv.dir)
	}
	rest := fs.Args()
	if len(rest) < 2 {
		return invocation{}, errors.New("no command: want `-- PATH ARGV0 [ARG…]`")
	}
	inv.path, inv.argv = rest[0], rest[1:]
	return inv, nil
}

// RunInit is the box's init, the binary mode Start runs under InitName in a fresh user and mount
// namespace with CAP_SYS_ADMIN in it. It lays the mounts the scope asks for, enters the working
// directory, drops every capability and execs the command in its own process. It returns only when
// the command never ran, with the exit code; the failure, naming the step, goes to the status
// descriptor, or to stderr when the command line names none that is open.
func RunInit(args []string, stderr io.Writer) int {
	// Capabilities and no_new_privs are per thread: they are dropped on, and the exec runs from, this
	// one.
	runtime.LockOSThread()
	inv, err := parseInitArgs(args)
	if err != nil {
		_, _ = fmt.Fprintf(stderr, "%s: %s\n", InitName, err)
		return exitBoxFailed
	}
	syscall.CloseOnExec(inv.statusFD)
	err = enter(inv)
	status := os.NewFile(uintptr(inv.statusFD), "sandbox-status")
	if _, werr := io.WriteString(status, err.Error()); werr != nil {
		_, _ = fmt.Fprintf(stderr, "%s: %s\n", InitName, err)
	}
	return exitBoxFailed
}

// enter builds the box and execs the command; it returns only the error of the step that failed.
func enter(inv invocation) error {
	for _, root := range inv.scope.roots() {
		if err := checkRoot(root); err != nil {
			return err
		}
	}
	before, err := readMountinfo()
	if err != nil {
		return err
	}
	if err := unix.Mount("none", "/", "", unix.MS_REC|unix.MS_PRIVATE, ""); err != nil {
		return fmt.Errorf("make every mount private: %w", err)
	}
	for _, root := range binds(before, inv.scope) {
		if err := unix.Mount(root, root, "", unix.MS_BIND|unix.MS_REC, ""); err != nil {
			return fmt.Errorf("bind %s onto itself: %w", root, err)
		}
	}
	after, err := readMountinfo()
	if err != nil {
		return err
	}
	// mount_setattr sets the read-only flag alone, so the flags the kernel locked on these mounts
	// when it copied them into this namespace (nosuid, nodev, noexec, atime) stay as they are.
	ro := &unix.MountAttr{Attr_set: unix.MOUNT_ATTR_RDONLY}
	for _, point := range remounts(after, inv.scope) {
		if err := unix.MountSetattr(unix.AT_FDCWD, point, 0, ro); err != nil {
			return fmt.Errorf("make %s read-only: %w", point, err)
		}
	}
	if err := unix.Chdir(inv.dir); err != nil {
		return fmt.Errorf("enter %s: %w", inv.dir, err)
	}
	if err := unix.Prctl(unix.PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0); err != nil {
		return fmt.Errorf("set no_new_privs: %w", err)
	}
	// Zero permitted and inheritable sets clear the ambient set with them; the exec, as a non-root
	// uid, then grants nothing.
	hdr := unix.CapUserHeader{Version: unix.LINUX_CAPABILITY_VERSION_3}
	var data [2]unix.CapUserData
	if err := unix.Capset(&hdr, &data[0]); err != nil {
		return fmt.Errorf("drop capabilities: %w", err)
	}
	err = unix.Exec(inv.path, inv.argv, os.Environ())
	return fmt.Errorf("exec %s: %w", inv.path, err)
}

// checkRoot refuses a root that is no longer the directory the scope was resolved to: gone, not a
// directory, or reached through a symlink.
func checkRoot(root string) error {
	resolved, err := filepath.EvalSymlinks(root)
	if err != nil {
		return fmt.Errorf("scope root %s: %w", root, err)
	}
	if resolved != root {
		return fmt.Errorf("scope root %s resolves to %s", root, resolved)
	}
	info, err := os.Stat(root)
	if err != nil {
		return fmt.Errorf("scope root %s: %w", root, err)
	}
	if !info.IsDir() {
		return fmt.Errorf("scope root %s is not a directory", root)
	}
	return nil
}
