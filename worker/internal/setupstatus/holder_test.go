package setupstatus

import (
	"sync"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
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
