package setup

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"golang.org/x/sys/unix"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setupstatus"
)

// holdLockEnv selects TestHoldCheckoutSetupLockHelper's helper role in a child test binary; its
// value is the checkout whose setup lock the child holds.
const holdLockEnv = "KUBECODER_TEST_HOLD_CHECKOUT_LOCK"

// writeGitCheckout materialises a controller-clone-shaped checkout: a `.git` directory beside a
// manifest whose `root` component runs the given setup statements.
func writeGitCheckout(t *testing.T, workRoot, dir string, statements ...string) {
	t.Helper()
	writeProjectManifest(t, workRoot, dir, statements...)
	if err := os.Mkdir(filepath.Join(workRoot, dir, ".git"), 0o755); err != nil {
		t.Fatal(err)
	}
}

// holdCheckoutLock takes the checkout's setup lock through a descriptor of its own, standing for
// another env pod mid-setup. flock contends between open file descriptions, so the walk in this
// same process waits on it. The returned release drops it; cleanup drops it regardless.
func holdCheckoutLock(t *testing.T, checkout string) (release func()) {
	t.Helper()
	f, err := os.OpenFile(filepath.Join(checkout, ".git", checkoutSetupLockName), os.O_RDONLY|os.O_CREATE, 0o644)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { f.Close() })
	if err := unix.Flock(int(f.Fd()), unix.LOCK_EX|unix.LOCK_NB); err != nil {
		t.Fatalf("take %s's setup lock: %v (still held by the walk?)", checkout, err)
	}
	return func() { f.Close() }
}

// lockBounds sets the wait bound and poll interval for one test.
func lockBounds(t *testing.T, wait, poll time.Duration) {
	t.Helper()
	prevWait, prevPoll := checkoutSetupLockWait, checkoutSetupLockPoll
	checkoutSetupLockWait, checkoutSetupLockPoll = wait, poll
	t.Cleanup(func() { checkoutSetupLockWait, checkoutSetupLockPoll = prevWait, prevPoll })
}

// waitUntil polls cond until it holds, failing the test after 10 s.
func waitUntil(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

// awaitDone waits for a walk launched in a goroutine to return.
func awaitDone(t *testing.T, done <-chan struct{}, what string) {
	t.Helper()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatalf("%s never returned", what)
	}
}

// stepRunning reports whether the holder's latest status shows the named step running.
func stepRunning(holder *setupstatus.Holder, name string) bool {
	return stepByName(holder.Snapshot())[name].Status == contracts.SetupStepStatusRunning
}

// eventLog is an ordered record of walked statements, shared by the runners of several walks.
type eventLog struct {
	mu     sync.Mutex
	events []string
}

func (l *eventLog) add(e string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.events = append(l.events, e)
}

func (l *eventLog) snapshot() []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return slices.Clone(l.events)
}

// walkRunner stands for one env's runner. It logs "<env> start|end <statement>" around each walked
// statement and passes the apt steps silently. With hold set, it closes entered inside the statement
// and blocks there until hold is closed.
type walkRunner struct {
	env     string
	log     *eventLog
	entered chan struct{}
	hold    chan struct{}
}

func (r *walkRunner) Run(spec wexec.Spec) (string, error) {
	line := strings.Join(spec.Args, " ")
	if strings.HasPrefix(line, "sudo ") {
		return "", nil
	}
	r.log.add(r.env + " start " + line)
	if r.hold != nil {
		close(r.entered)
		<-r.hold
	}
	r.log.add(r.env + " end " + line)
	return "", nil
}

// Two env pods reaching one shared checkout together take turns: the second waits while the first
// runs the checkout's setup, then runs its own. Nothing marks the checkout "already set up", and the
// lock lives in the checkout's git directory, leaving the working tree as it was.
func TestAdvisoryWalkSerializesTwoEnvsOnOneCheckout(t *testing.T) {
	lockBounds(t, time.Minute, 5*time.Millisecond)
	root := t.TempDir()
	writeGitCheckout(t, root, "shared", "install")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: root, RepoDirs: []string{"shared"}})

	log := &eventLog{}
	runnerA := &walkRunner{env: "A", log: log, entered: make(chan struct{}), hold: make(chan struct{})}
	doneA := make(chan struct{})
	go func() {
		defer close(doneA)
		RunAdvisorySetup(context.Background(), cfg, runnerA, setupstatus.New(), gitAuthSettled(), io.Discard)
	}()
	select {
	case <-runnerA.entered:
	case <-time.After(10 * time.Second):
		t.Fatal("env A's setup statement never started")
	}

	holderB := setupstatus.New()
	doneB := make(chan struct{})
	go func() {
		defer close(doneB)
		RunAdvisorySetup(context.Background(), cfg, &walkRunner{env: "B", log: log}, holderB, gitAuthSettled(), io.Discard)
	}()
	waitUntil(t, "env B's walk step to start", func() bool { return stepRunning(holderB, "project-setup-shared") })
	time.Sleep(20 * checkoutSetupLockPoll)
	if got, want := log.snapshot(), []string{"A start install"}; !slices.Equal(got, want) {
		t.Fatalf("while A holds the checkout, statements = %v, want %v (B must wait)", got, want)
	}

	close(runnerA.hold)
	awaitDone(t, doneA, "env A's walk")
	awaitDone(t, doneB, "env B's walk")

	want := []string{"A start install", "A end install", "B start install", "B end install"}
	if got := log.snapshot(); !slices.Equal(got, want) {
		t.Fatalf("statements = %v, want %v (each env runs the setup, one after the other)", got, want)
	}
	stepB := stepByName(holderB.Snapshot())["project-setup-shared"]
	if stepB.Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("B's step status = %q, want succeeded", stepB.Status)
	}
	if !strings.Contains(stepB.OutputTail, "waiting for it to finish") {
		t.Errorf("B's step tail = %q, want the note that it waited on another environment", stepB.OutputTail)
	}

	checkout := filepath.Join(root, "shared")
	if _, err := os.Stat(filepath.Join(checkout, ".git", checkoutSetupLockName)); err != nil {
		t.Errorf("the lock is not in the checkout's git directory: %v", err)
	}
	entries, err := os.ReadDir(checkout)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, e := range entries {
		names = append(names, e.Name())
	}
	if want := []string{".git", ".kubecoder"}; !slices.Equal(names, want) {
		t.Errorf("working tree entries = %v, want %v (the lock leaves no file in the tree)", names, want)
	}
}

// TestHoldCheckoutSetupLockHelper is no test of its own. TestAdvisoryWalkProceedsWhenTheLockHolderDies
// runs the test binary with it selected, standing for another env pod's worker holding a checkout's
// setup lock: it takes the lock, says "locked" on stdout, and sleeps until killed.
func TestHoldCheckoutSetupLockHelper(t *testing.T) {
	checkout := os.Getenv(holdLockEnv)
	if checkout == "" {
		t.Skip("helper process for TestAdvisoryWalkProceedsWhenTheLockHolderDies")
	}
	release, err := lockCheckoutSetup(context.Background(), checkout, io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	fmt.Println("locked")
	time.Sleep(time.Hour)
}

// A holder that dies frees the next contender: the kernel drops a dead process's lock, so an env pod
// killed mid-setup never strands the next one, and no staleness rule is involved.
func TestAdvisoryWalkProceedsWhenTheLockHolderDies(t *testing.T) {
	lockBounds(t, time.Minute, 5*time.Millisecond)
	root := t.TempDir()
	writeGitCheckout(t, root, "shared", "install")
	checkout := filepath.Join(root, "shared")

	holder := exec.Command(os.Args[0], "-test.run=^TestHoldCheckoutSetupLockHelper$")
	holder.Env = append(os.Environ(), holdLockEnv+"="+checkout)
	stdout, err := holder.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := holder.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		holder.Process.Kill()
		holder.Wait()
	})
	locked := make(chan bool, 1)
	go func() {
		scanner := bufio.NewScanner(stdout)
		for scanner.Scan() {
			if scanner.Text() == "locked" {
				locked <- true
				return
			}
		}
		locked <- false
	}()
	select {
	case ok := <-locked:
		if !ok {
			t.Fatal("the holder process exited without taking the lock")
		}
	case <-time.After(30 * time.Second):
		t.Fatal("the holder process never took the lock")
	}

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: root, RepoDirs: []string{"shared"}})
	log := &eventLog{}
	status := setupstatus.New()
	done := make(chan struct{})
	go func() {
		defer close(done)
		RunAdvisorySetup(context.Background(), cfg, &walkRunner{env: "B", log: log}, status, gitAuthSettled(), io.Discard)
	}()
	waitUntil(t, "the walk step to start", func() bool { return stepRunning(status, "project-setup-shared") })
	time.Sleep(20 * checkoutSetupLockPoll)
	if got := log.snapshot(); len(got) != 0 {
		t.Fatalf("statements = %v while another process holds the lock, want none", got)
	}

	if err := holder.Process.Kill(); err != nil {
		t.Fatal(err)
	}
	awaitDone(t, done, "the walk")

	if got, want := log.snapshot(), []string{"B start install", "B end install"}; !slices.Equal(got, want) {
		t.Fatalf("statements = %v, want %v (the dead holder's lock is released)", got, want)
	}
	if st := stepByName(status.Snapshot())["project-setup-shared"].Status; st != contracts.SetupStepStatusSucceeded {
		t.Errorf("step status = %q, want succeeded", st)
	}
}

// A wait that outlasts its bound fails only that checkout's step, with none of its statements run
// and a tail saying it gave up on another environment's setup. The walk carries on with the next
// checkout and the env's own `setup:` lines.
func TestAdvisoryWalkFailsOnlyTheCheckoutWhoseLockWaitExpires(t *testing.T) {
	lockBounds(t, 50*time.Millisecond, 5*time.Millisecond)
	root := t.TempDir()
	writeGitCheckout(t, root, "busy", "b1")
	writeGitCheckout(t, root, "free", "f1")
	holdCheckoutLock(t, filepath.Join(root, "busy"))
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot: root,
		Setup:    []string{"make build"},
		RepoDirs: []string{"busy", "free"},
	})
	cfg.Env.Cwd = "free"

	rec := &recordingRunner{}
	status := setupstatus.New()
	var sink strings.Builder
	RunAdvisorySetup(context.Background(), cfg, rec, status, gitAuthSettled(), &sink)

	if got, want := rec.lines(), []string{"sudo /usr/bin/apt-get update", "f1", "make build"}; !equalStrings(got, want) {
		t.Fatalf("invocations = %v, want %v (none of busy's statements run)", got, want)
	}
	snap := status.Snapshot()
	steps := stepByName(snap)
	busy := steps["project-setup-busy"]
	if busy.Status != contracts.SetupStepStatusFailed {
		t.Errorf("project-setup-busy status = %q, want failed", busy.Status)
	}
	wantTail := "gave up after 50ms waiting for another environment's setup of busy to finish; none of its setup statements ran"
	if !strings.Contains(busy.OutputTail, wantTail) {
		t.Errorf("project-setup-busy tail = %q, want it to contain %q", busy.OutputTail, wantTail)
	}
	if !strings.Contains(sink.String(), wantTail) {
		t.Errorf("relay sink missing %q\n--- relayed ---\n%s", wantTail, sink.String())
	}
	for _, name := range []string{"project-setup-free", "setup-1"} {
		if steps[name].Status != contracts.SetupStepStatusSucceeded {
			t.Errorf("%s status = %q, want succeeded (the walk carries on)", name, steps[name].Status)
		}
	}
	if snap.Overall != contracts.SetupStepStatusFailed {
		t.Errorf("overall = %q, want failed", snap.Overall)
	}
}

// Shutdown during the wait ends the sequence with nothing run: the waiting step is left running, as a
// cancelled sequence leaves its in-flight step, and not recorded failed.
func TestAdvisoryWalkShutdownDuringTheLockWaitRunsNothing(t *testing.T) {
	lockBounds(t, time.Minute, 5*time.Millisecond)
	root := t.TempDir()
	writeGitCheckout(t, root, "busy", "b1")
	holdCheckoutLock(t, filepath.Join(root, "busy"))
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot: root,
		Setup:    []string{"make build"},
		RepoDirs: []string{"busy"},
	})
	cfg.Env.Cwd = "busy"

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	log := &eventLog{}
	status := setupstatus.New()
	done := make(chan struct{})
	go func() {
		defer close(done)
		RunAdvisorySetup(ctx, cfg, &walkRunner{env: "A", log: log}, status, gitAuthSettled(), io.Discard)
	}()
	waitUntil(t, "the walk step to start", func() bool { return stepRunning(status, "project-setup-busy") })
	cancel()
	awaitDone(t, done, "the walk")

	if got := log.snapshot(); len(got) != 0 {
		t.Fatalf("statements = %v after shutdown during the wait, want none", got)
	}
	snap := status.Snapshot()
	if got, want := advisoryStepNames(snap), []string{"apt-update", "apt-install", "project-setup-busy"}; !equalStrings(got, want) {
		t.Fatalf("steps = %v, want %v (nothing past the waiting step)", got, want)
	}
	if st := stepByName(snap)["project-setup-busy"].Status; st != contracts.SetupStepStatusRunning {
		t.Errorf("project-setup-busy status = %q, want running (left as it was, not failed)", st)
	}
}

// The lock covers the statements and nothing more: a checkout with no manifest or a malformed one
// never takes it, so another env holding it delays neither. The lock is released once the
// statements finish, a failing run included. A checkout with no git directory runs unlocked, and no
// lock file is created in it.
func TestAdvisoryWalkLocksOnlyAroundTheStatements(t *testing.T) {
	lockBounds(t, time.Minute, 5*time.Millisecond)
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "bare", ".git"), 0o755); err != nil {
		t.Fatal(err)
	}
	writeRawProjectManifest(t, root, "broken", "projects:\n  root:\n    setup: [oops\n")
	if err := os.Mkdir(filepath.Join(root, "broken", ".git"), 0o755); err != nil {
		t.Fatal(err)
	}
	writeGitCheckout(t, root, "failing", "boom")
	writeProjectManifest(t, root, "plain", "p1")
	holdCheckoutLock(t, filepath.Join(root, "bare"))
	holdCheckoutLock(t, filepath.Join(root, "broken"))
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot: root,
		RepoDirs: []string{"bare", "broken", "failing", "plain"},
	})

	// Calls: 0 = apt-update, 1 = boom (fails), 2 = p1.
	rec := &recordingRunner{failAt: map[int]bool{1: true}}
	status := setupstatus.New()
	finished := make(chan struct{})
	go func() {
		defer close(finished)
		RunAdvisorySetup(context.Background(), cfg, rec, status, gitAuthSettled(), io.Discard)
	}()
	awaitDone(t, finished, "the walk (a held lock on a checkout with no runnable manifest must not block it)")

	if got, want := rec.lines(), []string{"sudo /usr/bin/apt-get update", "boom", "p1"}; !equalStrings(got, want) {
		t.Fatalf("invocations = %v, want %v", got, want)
	}
	steps := stepByName(status.Snapshot())
	if tail := steps["project-setup-broken"].OutputTail; strings.Contains(tail, "waiting") {
		t.Errorf("project-setup-broken tail = %q, want the parse error alone (no lock taken)", tail)
	}
	if st := steps["project-setup-failing"].Status; st != contracts.SetupStepStatusFailed {
		t.Errorf("project-setup-failing status = %q, want failed", st)
	}
	holdCheckoutLock(t, filepath.Join(root, "failing"))
	if st := steps["project-setup-plain"].Status; st != contracts.SetupStepStatusSucceeded {
		t.Errorf("project-setup-plain status = %q, want succeeded (runs unlocked)", st)
	}
	entries, err := os.ReadDir(filepath.Join(root, "plain"))
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 || entries[0].Name() != ".kubecoder" {
		t.Errorf("a checkout with no git directory gained entries: %v, want only .kubecoder", entries)
	}
}
