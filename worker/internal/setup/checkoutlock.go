package setup

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"time"

	"golang.org/x/sys/unix"
)

// checkoutSetupLockName is the walk's per-checkout setup lock, kept in the checkout's git directory
// so it never appears in the working tree.
const checkoutSetupLockName = "kubecoder-setup.lock"

// checkoutSetupLockWait bounds the walk's wait for another environment's setup of the same
// checkout. It outlasts a realistic dependency install: the bound exists for a setup that hangs,
// since one whose process dies releases the lock with it. checkoutSetupLockPoll is how often the
// wait retries the lock.
var (
	checkoutSetupLockWait = 30 * time.Minute
	checkoutSetupLockPoll = time.Second
)

// errCheckoutSetupLockExpired is lockCheckoutSetup's answer when checkoutSetupLockWait ran out with
// the lock still held elsewhere.
var errCheckoutSetupLockExpired = errors.New("checkout setup lock wait expired")

// lockCheckoutSetup takes the exclusive setup lock of the checkout at root, so two env pods sharing
// one working tree (a `shared: true` checkout) never run its setup statements at once. The lock is
// a flock on <root>/.git/kubecoder-setup.lock: every env pod runs on the one node, so the kernel
// arbitrates across pods, and it drops the lock when the holding process dies. A checkout whose
// .git is not a directory is not a controller clone; it runs unlocked and nothing is created in it.
//
// When the lock is held elsewhere it writes one line saying so to note, then retries until it gets
// the lock, ctx ends (ctx.Err()), or checkoutSetupLockWait passes (errCheckoutSetupLockExpired).
// The returned release drops the lock.
func lockCheckoutSetup(ctx context.Context, root string, note io.Writer) (release func(), err error) {
	gitDir := filepath.Join(root, ".git")
	if info, err := os.Stat(gitDir); err != nil || !info.IsDir() {
		return func() {}, nil
	}
	// O_RDONLY suffices for flock, so an env running as another uid can still open a lock file an
	// earlier env created. os.OpenFile sets O_CLOEXEC, so a statement that leaves a daemon behind
	// does not inherit the lock.
	f, err := os.OpenFile(filepath.Join(gitDir, checkoutSetupLockName), os.O_RDONLY|os.O_CREATE, 0o644)
	if err != nil {
		return nil, err
	}
	deadline := time.NewTimer(checkoutSetupLockWait)
	defer deadline.Stop()
	for waiting := false; ; waiting = true {
		err := unix.Flock(int(f.Fd()), unix.LOCK_EX|unix.LOCK_NB)
		if err == nil {
			return func() { f.Close() }, nil
		}
		if !errors.Is(err, unix.EWOULDBLOCK) {
			f.Close()
			return nil, fmt.Errorf("lock %s: %w", f.Name(), err)
		}
		if !waiting {
			fmt.Fprintln(note, "another environment is running this checkout's setup; waiting for it to finish")
		}
		select {
		case <-ctx.Done():
			f.Close()
			return nil, ctx.Err()
		case <-deadline.C:
			f.Close()
			return nil, errCheckoutSetupLockExpired
		case <-time.After(checkoutSetupLockPoll):
		}
	}
}
