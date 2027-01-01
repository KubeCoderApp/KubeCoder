package setup

import (
	"context"
	"errors"
	"io"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setupstate"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setupstatus"
)

// gitAuthSettled stands for a gating chain whose github-auth step has already settled, for the tests
// that exercise the advisory sequence apart from that ordering.
func gitAuthSettled() <-chan struct{} {
	ch := make(chan struct{})
	close(ch)
	return ch
}

// authObservingRunner records every invocation together with the github-auth step's status at the
// moment it ran, and closes firstRun on its first call.
type authObservingRunner struct {
	state    *setupstate.SetupState
	firstRun chan struct{}

	mu    sync.Mutex
	lines []string
	auth  []contracts.StepStatus
}

func (r *authObservingRunner) Run(spec wexec.Spec) (string, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.lines) == 0 {
		close(r.firstRun)
	}
	r.lines = append(r.lines, strings.Join(spec.Args, " "))
	r.auth = append(r.auth, r.state.Snapshot().Steps[0].Status)
	return "", nil
}

func (r *authObservingRunner) observed() ([]string, []contracts.StepStatus) {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]string(nil), r.lines...), append([]contracts.StepStatus(nil), r.auth...)
}

// gatedWalkConfig is one walked checkout carrying a manifest plus one `setup:` line, so both halves
// of what waits on github-auth run.
func gatedWalkConfig(t *testing.T) *config.Config {
	t.Helper()
	root := t.TempDir()
	writeProjectManifest(t, root, "primary", "p1")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot: root,
		Setup:    []string{"make build"},
		RepoDirs: []string{"primary"},
	})
	cfg.Env.Cwd = "primary"
	return cfg
}

// runGatedWalk launches the gating chain (github-auth with outcome authErr, then render-claude-md)
// and the advisory sequence side by side, as main.go does. github-auth holds until the advisory's
// first subprocess — the apt update — has run, then a further 50 ms: the window an unordered walk
// would run in.
func runGatedWalk(t *testing.T, authErr error) (*authObservingRunner, *setupstate.SetupState, *setupstatus.Holder) {
	t.Helper()
	cfg := gatedWalkConfig(t)
	state := setupstate.New([]string{StepGithubAuth, StepRenderClaude})
	rec := &authObservingRunner{state: state, firstRun: make(chan struct{})}

	chainDone := make(chan struct{})
	go func() {
		defer close(chainDone)
		setupstate.RunSetup([]setupstate.Step{
			{Name: StepGithubAuth, Enabled: true, Run: func() error {
				select {
				case <-rec.firstRun:
				case <-time.After(5 * time.Second):
				}
				time.Sleep(50 * time.Millisecond)
				return authErr
			}},
			{Name: StepRenderClaude, Enabled: true, Run: func() error { return nil }},
		}, state)
	}()

	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, state.Settled(StepGithubAuth), io.Discard)
	<-chainDone
	return rec, state, holder
}

// assertGatedOrder checks the apt update ran before github-auth settled, and that the walked
// statement and the `setup:` line each ran only after github-auth reached wantAuth.
func assertGatedOrder(t *testing.T, rec *authObservingRunner, wantAuth contracts.StepStatus) {
	t.Helper()
	lines, auth := rec.observed()
	wantLines := []string{"sudo /usr/bin/apt-get update", "p1", "make build"}
	if !equalStrings(lines, wantLines) {
		t.Fatalf("invocations = %v, want %v", lines, wantLines)
	}
	if auth[0] != contracts.StepStatusPending && auth[0] != contracts.StepStatusInProgress {
		t.Errorf("apt update ran with github-auth %q, want it unsettled (the apt steps do not wait)", auth[0])
	}
	for i := 1; i < len(lines); i++ {
		if auth[i] != wantAuth {
			t.Errorf("%q ran with github-auth %q, want %q", lines[i], auth[i], wantAuth)
		}
	}
}

// V04: the walk and the `setup:` lines run only after github-auth has written the credential.
func TestAdvisoryWalkWaitsForGithubAuthToSucceed(t *testing.T) {
	rec, state, holder := runGatedWalk(t, nil)

	assertGatedOrder(t, rec, contracts.StepStatusDone)
	if _, final := holder.SnapshotFinal(); !final {
		t.Error("advisory sequence not final, want final")
	}
	if !state.Snapshot().Ready {
		t.Error("gating chain not ready, want ready")
	}
}

// V05: a failed github-auth stops the gating chain, and the walk goes ahead instead of waiting on it.
func TestAdvisoryWalkProceedsAfterGithubAuthFails(t *testing.T) {
	rec, state, holder := runGatedWalk(t, errors.New("no token"))

	assertGatedOrder(t, rec, contracts.StepStatusFailed)
	if _, final := holder.SnapshotFinal(); !final {
		t.Error("advisory sequence not final after a failed github-auth, want final")
	}
	if phase := state.Snapshot().Phase; phase != setupstate.PhaseError {
		t.Errorf("gating phase = %q, want %q", phase, setupstate.PhaseError)
	}
}

// V05: shutdown while the sequence waits on github-auth launches nothing further and leaves the
// sequence unfinished; the gating chain then completes on its own.
func TestAdvisoryStopsWhenCancelledWaitingForGithubAuth(t *testing.T) {
	cfg := gatedWalkConfig(t)
	state := setupstate.New([]string{StepGithubAuth})
	rec := &authObservingRunner{state: state, firstRun: make(chan struct{})}

	release := make(chan struct{})
	chainDone := make(chan struct{})
	go func() {
		defer close(chainDone)
		setupstate.RunSetup([]setupstate.Step{
			{Name: StepGithubAuth, Enabled: true, Run: func() error { <-release; return nil }},
		}, state)
	}()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	holder := setupstatus.New()
	advisoryDone := make(chan struct{})
	go func() {
		defer close(advisoryDone)
		RunAdvisorySetup(ctx, cfg, rec, holder, state.Settled(StepGithubAuth), io.Discard)
	}()

	// apt-install is the last step the sequence publishes before it waits on github-auth.
	deadline := time.Now().Add(5 * time.Second)
	for {
		if _, ok := stepByName(holder.Snapshot())["apt-install"]; ok {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the advisory sequence never reached the wait on github-auth")
		}
		time.Sleep(5 * time.Millisecond)
	}
	cancel()
	select {
	case <-advisoryDone:
	case <-time.After(5 * time.Second):
		t.Fatal("the advisory sequence did not stop on cancellation while waiting on github-auth")
	}

	if lines, _ := rec.observed(); !equalStrings(lines, []string{"sudo /usr/bin/apt-get update"}) {
		t.Errorf("invocations = %v, want only the apt update", lines)
	}
	if _, final := holder.SnapshotFinal(); final {
		t.Error("a cancelled sequence marked the holder final, want not final")
	}

	close(release)
	<-chainDone
	if !state.Snapshot().Ready {
		t.Error("gating chain not ready after github-auth finished, want ready")
	}
}
