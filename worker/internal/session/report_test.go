package session

import (
	"sync"
	"testing"
)

// TS-05-01: Put then Read returns the stored report; a second Put for the same name is
// last-writer-wins.
func TestReportHolderPutReadLastWriterWins(t *testing.T) {
	h := NewReportHolder()
	if _, ok := h.Read("claude"); ok {
		t.Errorf("empty holder Read returned ok=true")
	}
	h.Put("claude", Report{SessionId: "id-1", Cwd: "/work/a"})
	got, ok := h.Read("claude")
	if !ok || got.SessionId != "id-1" || got.Cwd != "/work/a" {
		t.Errorf("Read = %+v ok=%v, want {id-1,/work/a} present", got, ok)
	}
	h.Put("claude", Report{SessionId: "id-2", Cwd: "/work/b"})
	got, _ = h.Read("claude")
	if got.SessionId != "id-2" || got.Cwd != "/work/b" {
		t.Errorf("Read = %+v, want the last-written {id-2,/work/b}", got)
	}
}

// TS-05-02: Clear drops the report (the stale-id guard); Read then reports absent.
func TestReportHolderClear(t *testing.T) {
	h := NewReportHolder()
	h.Put("claude", Report{SessionId: "id-1"})
	h.Clear("claude")
	if r, ok := h.Read("claude"); ok || r.SessionId != "" {
		t.Errorf("after Clear, Read = %+v ok=%v, want absent/zero", r, ok)
	}
	// Clear of an absent name is a no-op.
	h.Clear("never-existed")
}

// The holder is safe for concurrent Put/Read/Clear (its own mutex), exercised under -race.
func TestReportHolderConcurrent(t *testing.T) {
	h := NewReportHolder()
	var wg sync.WaitGroup
	wg.Add(3)
	go func() {
		defer wg.Done()
		for i := 0; i < 200; i++ {
			h.Put("claude", Report{SessionId: "id"})
		}
	}()
	go func() {
		defer wg.Done()
		for i := 0; i < 200; i++ {
			h.Read("claude")
		}
	}()
	go func() {
		defer wg.Done()
		for i := 0; i < 200; i++ {
			h.Clear("claude")
		}
	}()
	wg.Wait()
}
