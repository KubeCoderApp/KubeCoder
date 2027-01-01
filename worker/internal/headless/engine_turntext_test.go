package headless

import (
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// A turn's reply carries every text the turn produced. A turn that backgrounds work spans several
// `result` events, each one an answer the model wrote, so a reply built from the last alone loses
// what an earlier one said — a close-out among it.

// TS-216-01 (V10): the texts of a turn's result events reach the turn record joined in stream order,
// so a close-out written before the turn backgrounded a wait is visible to a driver reading the
// reply. The error flag is the final result's.
func TestTurnReplyCarriesEveryResultText(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}

	lines := []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"system","subtype":"task_started","task_id":"t1","task_type":"local_agent","is_backgrounded":true}`,
		// The model writes its close-out and yields with the task still running.
		`{"type":"result","result":"close-out: the sweep found two","session_id":"s"}`,
		`{"type":"system","subtype":"task_notification","task_id":"t1"}`,
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"result","result":"the sweep failed","is_error":true,"session_id":"s"}`,
	}

	p, result := driveCapture(t, e, sp, snap.Name, lines)
	if result.Result == nil {
		t.Fatal("the turn resolved with no result text")
	}
	want := "close-out: the sweep found two\n\nthe sweep failed"
	if got := *result.Result; got != want {
		t.Errorf("result = %q, want both texts in order: %q", got, want)
	}
	if result.IsError == nil || !*result.IsError {
		t.Errorf("isError = %v, want the final result's true", result.IsError)
	}
	p.waitKilled(t)
}
