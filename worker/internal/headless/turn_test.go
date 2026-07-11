package headless

import (
	"encoding/json"
	"testing"
)

// obj parses a JSON literal into a stream-json event map for the tracker tests.
func obj(t *testing.T, raw string) map[string]any {
	t.Helper()
	var m map[string]any
	if err := json.Unmarshal([]byte(raw), &m); err != nil {
		t.Fatalf("bad test json %q: %v", raw, err)
	}
	return m
}

// TestTurnTracker covers the six documented Python cases: one-shot; inline sub-agent; single
// background task; multiple concurrent background tasks; errored result; untracked-id notification.
func TestTurnTracker(t *testing.T) {
	t.Run("one-shot result is terminal", func(t *testing.T) {
		tr := newTurnTracker()
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("bare result should be terminal")
		}
	})

	t.Run("inline sub-agent already cleared by result", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a"}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("result after inline sub-agent cleared should be terminal")
		}
	})

	t.Run("single background task yields then completes", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a"}`))
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("result while a background task is pending is NOT terminal (background yield)")
		}
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("result after the background task completes IS terminal")
		}
	})

	t.Run("multiple concurrent background tasks", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a"}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"b"}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("result with one task still pending is NOT terminal")
		}
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"b"}`))
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("result after both tasks complete IS terminal")
		}
	})

	t.Run("errored result is terminal even with work pending", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a"}`))
		if !tr.observe(obj(t, `{"type":"result","is_error":true}`)) {
			t.Fatal("an errored result is terminal even with pending work")
		}
	})

	t.Run("untracked-id notification ignored", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a"}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"zzz"}`)) // unknown id
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("an untracked notification must not clear a real pending task")
		}
	})
}

func TestExtractSessionID(t *testing.T) {
	if got := extractSessionID(obj(t, `{"type":"system","subtype":"init","session_id":"s1"}`)); got != "s1" {
		t.Errorf("init session id = %q, want s1", got)
	}
	if got := extractSessionID(obj(t, `{"type":"result","session_id":"s2"}`)); got != "s2" {
		t.Errorf("result session id = %q, want s2", got)
	}
	if got := extractSessionID(obj(t, `{"type":"assistant"}`)); got != "" {
		t.Errorf("assistant session id = %q, want empty", got)
	}
}

func TestExtractResult(t *testing.T) {
	text, isErr, ok := extractResult(obj(t, `{"type":"result","result":"done","is_error":false}`))
	if !ok || text != "done" || isErr {
		t.Errorf("extractResult = (%q,%v,%v)", text, isErr, ok)
	}
	if _, _, ok := extractResult(obj(t, `{"type":"assistant"}`)); ok {
		t.Error("non-result should report ok=false")
	}
}
