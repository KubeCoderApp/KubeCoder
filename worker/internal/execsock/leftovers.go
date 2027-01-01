package execsock

import (
	"bytes"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"golang.org/x/sys/unix"
)

const (
	// leftoversDeadline bounds the wait for killed processes to be gone. Only a process stuck in the
	// kernel outlasts a SIGKILL this long, and it must not hold the build slot.
	leftoversDeadline = 5 * time.Second
	// leftoversStep is the pause between two looks at what is still there.
	leftoversStep = 10 * time.Millisecond
)

// leftovers is the build daemon's hold on the processes a build starts and does not end: a service a
// step put in the background, one that made itself a daemon, a step whose build was abandoned. Left
// alone they run on as root in the builder and keep their ports, which are the whole pod's.
//
// Every container of the pod is in one PID namespace, so a pid does not say whose process it is;
// ancestry does. The daemon is a child subreaper (adopt), so a process that loses its parent becomes
// the daemon's own child instead of pid 1's, however it detached. Everything a build started is
// therefore below this daemon, and nothing any other container runs ever is.
type leftovers struct {
	// mu is held across every look at the daemon's children and what is done about it. Only its holder
	// reaps, and an unreaped child's pid cannot be reused, so a signal reaches the process that was
	// looked at and no other.
	mu sync.Mutex
	// executor is the running executor's pid. os/exec waits for that child, so it is never reaped here.
	executor int
}

// child is one of the daemon's children: its pid and the kernel's name for it.
type child struct {
	pid  int
	name string
}

// adopt makes this process the parent of whatever its builds orphan, and reaps an orphan as soon as it
// exits. The reaping cannot wait for the build's end: a step that stops its own service and waits for
// the pid to disappear would wait on a zombie for ever.
func (l *leftovers) adopt() error {
	if err := unix.Prctl(unix.PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0); err != nil {
		return fmt.Errorf("become a child subreaper: %w", err)
	}
	exits := make(chan os.Signal, 1)
	signal.Notify(exits, unix.SIGCHLD)
	go func() {
		for range exits {
			if _, _, err := l.pass(false); err != nil {
				slog.Warn("could not reap a build's orphans", "error", err)
			}
		}
	}()
	return nil
}

// start starts an executor. The lock is what keeps a pass from reaping one that exits before its pid
// is on record, which would take its status from under os/exec.
func (l *leftovers) start(cmd *exec.Cmd) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	if err := cmd.Start(); err != nil {
		return err
	}
	l.executor = cmd.Process.Pid
	return nil
}

// end kills every process the build left and returns those it ended, once none is left. The caller
// has waited for the executor.
//
// Killing a child hands its own children to the daemon, so this goes round until a pass finds no child
// at all. That is proof, not luck: a living descendant hangs below some child of the daemon, and that
// child stays listed, as a zombie if it exits meanwhile, until a pass reaps it.
func (l *leftovers) end() ([]child, error) {
	l.mu.Lock()
	l.executor = 0
	l.mu.Unlock()

	var ended []child
	deadline := time.Now().Add(leftoversDeadline)
	for {
		found, running, err := l.pass(true)
		if err != nil {
			return ended, err
		}
		if found == 0 {
			return ended, nil
		}
		if time.Now().After(deadline) {
			ended = slices.DeleteFunc(ended, func(c child) bool { return slices.Contains(running, c) })
			return ended, fmt.Errorf("still running %s after they were killed: %s", leftoversDeadline, names(running))
		}
		for _, c := range running {
			if !slices.ContainsFunc(ended, func(e child) bool { return e.pid == c.pid }) {
				ended = append(ended, c)
			}
		}
		time.Sleep(leftoversStep)
	}
}

// pass looks at the daemon's children once: it reaps those that have exited and returns how many it
// found and which are still running, each of them killed if kill is set.
func (l *leftovers) pass(kill bool) (found int, running []child, err error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	children, err := l.children()
	if err != nil {
		return 0, nil, err
	}
	for _, c := range children {
		if pid, _ := unix.Wait4(c.pid, nil, unix.WNOHANG, nil); pid == c.pid {
			continue
		}
		running = append(running, c)
		if kill {
			_ = unix.Kill(c.pid, unix.SIGKILL)
		}
	}
	return len(children), running, nil
}

// children lists the daemon's children except the executor, those that have exited and are not yet
// reaped included.
func (l *leftovers) children() ([]child, error) {
	entries, err := os.ReadDir("/proc")
	if err != nil {
		return nil, fmt.Errorf("list the processes: %w", err)
	}
	self := os.Getpid()
	var out []child
	for _, e := range entries {
		pid, err := strconv.Atoi(e.Name())
		if err != nil || pid == l.executor {
			continue
		}
		stat, err := os.ReadFile(filepath.Join("/proc", e.Name(), "stat"))
		if errors.Is(err, fs.ErrNotExist) || errors.Is(err, unix.ESRCH) {
			continue // exited and reaped since the listing, so no child of this daemon
		}
		if err != nil {
			return nil, fmt.Errorf("read a process's parent: %w", err)
		}
		name, parent, err := parseStat(stat)
		if err != nil {
			return nil, fmt.Errorf("read a process's parent: %w", err)
		}
		if parent == self {
			out = append(out, child{pid: pid, name: name})
		}
	}
	return out, nil
}

// parseStat reads a process's name and its parent's pid out of /proc/<pid>/stat, which opens
// `<pid> (<name>) <state> <ppid>`. The name can hold spaces and parentheses, so it ends at the last
// closing one.
func parseStat(stat []byte) (name string, parent int, err error) {
	open, closing := bytes.IndexByte(stat, '('), bytes.LastIndexByte(stat, ')')
	if open < 0 || closing < open {
		return "", 0, fmt.Errorf("no process name in %q", stat)
	}
	fields := bytes.Fields(stat[closing+1:])
	if len(fields) < 2 {
		return "", 0, fmt.Errorf("no parent pid in %q", stat)
	}
	parent, err = strconv.Atoi(string(fields[1]))
	return string(stat[open+1 : closing]), parent, err
}

// names is the distinct names of children, in the order they were found.
func names(children []child) string {
	var out []string
	for _, c := range children {
		if !slices.Contains(out, c.name) {
			out = append(out, c.name)
		}
	}
	return strings.Join(out, ", ")
}
