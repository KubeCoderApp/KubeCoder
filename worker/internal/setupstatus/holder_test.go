package setupstatus

import (
	"sync"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/notify"
)

func TestSnapshotNilBeforeFirstReplace(t *testing.T) { // TS-02-01
	h := New()
	if got := h.Snapshot(); got != nil {
		t.Errorf("Snapshot before Replace = %+v, want nil", got)
	}
}

func TestReplaceSnapshotRoundTrip(t *testing.T) { // TS-02-02
	h := New()
	want := &contracts.SetupStatus{
		Overall: contracts.SetupStepStatusFailed,
		Steps: []contracts.SetupStep{
			{Name: "apt-update", Command: "apt-get update", Status: contracts.SetupStepStatusSucceeded},
			{Name: "setup-1", Command: "make build", Status: contracts.SetupStepStatusFailed, OutputTail: "boom"},
		},
	}
	h.Replace(want)

	got := h.Snapshot()
	if got == nil {
		t.Fatal("Snapshot after Replace = nil")
	}
	if got.Overall != want.Overall || len(got.Steps) != len(want.Steps) {
		t.Fatalf("Snapshot = %+v, want %+v", got, want)
	}
	for i := range want.Steps {
		if got.Steps[i] != want.Steps[i] {
			t.Errorf("step %d = %+v, want %+v", i, got.Steps[i], want.Steps[i])
		}
	}
}

func TestSnapshotIsDeepCopy(t *testing.T) { // TS-02-02
	h := New()
	h.Replace(&contracts.SetupStatus{
		Overall: contracts.SetupStepStatusSucceeded,
		Steps: []contracts.SetupStep{
			{Name: "apt-update", Status: contracts.SetupStepStatusSucceeded},
		},
	})

	// Mutating the returned slice must not affect a later Snapshot.
	first := h.Snapshot()
	first.Steps[0].Name = "tampered"
	first.Overall = contracts.SetupStepStatusFailed

	second := h.Snapshot()
	if second.Steps[0].Name != "apt-update" {
		t.Errorf("deep copy violated: step name = %q, want apt-update", second.Steps[0].Name)
	}
	if second.Overall != contracts.SetupStepStatusSucceeded {
		t.Errorf("deep copy violated: overall = %q, want succeeded", second.Overall)
	}
}

// TS-03-01: a Holder from New() with no SetSignal called defaults the fire to a no-op, so Replace
// does not panic on a nil signal.
func TestReplaceWithoutSetSignalDoesNotPanic(t *testing.T) {
	h := New()
	h.Replace(&contracts.SetupStatus{Overall: contracts.SetupStepStatusRunning})
	// Reaching here (no panic) is the assertion; confirm the value landed too.
	if got := h.Snapshot(); got == nil || got.Overall != contracts.SetupStepStatusRunning {
		t.Errorf("Snapshot = %+v, want overall running", got)
	}
}

// TS-03-02: SetSignal fires EXACTLY ONCE per Replace.
func TestSetSignalFiresOncePerReplace(t *testing.T) {
	h := New()
	fires := 0
	h.SetSignal(func() { fires++ })

	const n = 4
	for i := 0; i < n; i++ {
		h.Replace(&contracts.SetupStatus{Overall: contracts.SetupStepStatusRunning})
	}
	if fires != n {
		t.Errorf("fires = %d, want %d (one per Replace)", fires, n)
	}
}

// TS-03-03 (WK-08): the fire happens AFTER the write — a signal reading the PRIVATE h.status (no
// re-lock via Snapshot, which would deadlock on the non-reentrant mutex) already observes the new
// value at fire time.
func TestSignalFiresAfterStatusObservable(t *testing.T) {
	h := New()
	var atFire *contracts.SetupStatus
	h.SetSignal(func() { atFire = h.status })

	want := &contracts.SetupStatus{Overall: contracts.SetupStepStatusSucceeded}
	h.Replace(want)
	if atFire == nil || atFire.Overall != contracts.SetupStepStatusSucceeded {
		t.Errorf("status at fire time = %+v, want it already the new succeeded value (WK-08)", atFire)
	}
}

// TS-03-04 (WK-09): a real notify.New() status-changed closure with NO subscriber makes Replace
// return promptly — the poke is dropped best-effort and never blocks the writer.
func TestReplaceBestEffortWithNoSubscriber(t *testing.T) {
	hub := notify.New()
	if hub.SubscriberCount() != 0 {
		t.Fatalf("expected no subscriber, got %d", hub.SubscriberCount())
	}
	h := New()
	h.SetSignal(func() {
		hub.Forward(contracts.AgentNotificationForward{EnvId: "env-x", Kind: contracts.NotificationKindStatusChanged})
	})

	done := make(chan struct{})
	go func() {
		h.Replace(&contracts.SetupStatus{Overall: contracts.SetupStepStatusRunning})
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("Replace blocked firing status-changed with no subscriber (best-effort violated)")
	}
}

func TestConcurrentReplaceSnapshotNoRace(t *testing.T) { // TS-02-03
	h := New()
	var wg sync.WaitGroup

	wg.Add(1)
	go func() {
		defer wg.Done()
		for i := 0; i < 1000; i++ {
			h.Replace(&contracts.SetupStatus{
				Overall: contracts.SetupStepStatusRunning,
				Steps: []contracts.SetupStep{
					{Name: "apt-update", Status: contracts.SetupStepStatusRunning},
				},
			})
		}
	}()

	wg.Add(1)
	go func() {
		defer wg.Done()
		for i := 0; i < 1000; i++ {
			_ = h.Snapshot()
		}
	}()

	wg.Wait()

	// A final, deterministic Replace must be reflected by Snapshot.
	h.Replace(&contracts.SetupStatus{Overall: contracts.SetupStepStatusSucceeded})
	if got := h.Snapshot(); got == nil || got.Overall != contracts.SetupStepStatusSucceeded {
		t.Errorf("final Snapshot = %+v, want overall succeeded", got)
	}
}
