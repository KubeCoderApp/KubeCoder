package headless

import (
	"strings"
	"testing"
	"time"
)

// constClock returns a fixed instant, so mapping assertions get a stable "[0s]" stamp.
func constClock(t time.Time) func() time.Time { return func() time.Time { return t } }

func TestCondenseInit(t *testing.T) {
	p := newStreamProcessor(constClock(time.Unix(1000, 0)))
	got := p.processLine(`{"type":"system","subtype":"init","model":"sonnet","session_id":"s1"}`)
	want := "[0s] [init] Session started (sonnet)"
	if len(got) != 1 || got[0] != want {
		t.Fatalf("init = %v, want [%q]", got, want)
	}
}

func TestCondenseInitDefaultModel(t *testing.T) {
	p := newStreamProcessor(constClock(time.Unix(1000, 0)))
	got := p.processLine(`{"type":"system","subtype":"init"}`)
	if len(got) != 1 || got[0] != "[0s] [init] Session started (unknown)" {
		t.Fatalf("init default model = %v", got)
	}
}

func TestCondenseAssistantTextAndToolUse(t *testing.T) {
	p := newStreamProcessor(constClock(time.Unix(1000, 0)))
	line := `{"type":"assistant","message":{"content":[` +
		`{"type":"text","text":"hello there"},` +
		`{"type":"tool_use","id":"t1","name":"Bash","input":{"description":"run tests"}}]}}`
	got := p.processLine(line)
	want := []string{"[0s] [text] hello there", "[0s] [tool_use: Bash] run tests"}
	if len(got) != 2 || got[0] != want[0] || got[1] != want[1] {
		t.Fatalf("assistant = %v, want %v", got, want)
	}
}

func TestCondenseAssistantSubAgentSuppressed(t *testing.T) {
	p := newStreamProcessor(constClock(time.Unix(1000, 0)))
	line := `{"type":"assistant","parent_tool_use_id":"x","message":{"content":[{"type":"text","text":"hi"}]}}`
	if got := p.processLine(line); len(got) != 0 {
		t.Fatalf("sub-agent assistant should be suppressed, got %v", got)
	}
}

func TestCondenseToolError(t *testing.T) {
	p := newStreamProcessor(constClock(time.Unix(1000, 0)))
	// First register the pending tool via a tool_use, then feed the error result.
	p.processLine(`{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t9","name":"Read","input":{"file_path":"/a/b.go"}}]}}`)
	got := p.processLine(`{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"t9","is_error":true,"content":"boom"}]}}`)
	want := "[0s] [tool_error: Read] boom"
	if len(got) != 1 || got[0] != want {
		t.Fatalf("tool_error = %v, want [%q]", got, want)
	}
}

// TS-216-03 (V11): a successful result records its text under the same truncation the failed one
// uses, so the log does not disagree with the reply the turn carries.
func TestCondenseResultDoneAndFailed(t *testing.T) {
	p := newStreamProcessor(constClock(time.Unix(1000, 0)))
	if got := p.processLine(`{"type":"result","duration_ms":2500,"result":"close-out: two found"}`); got[0] != "[0s] [result] Done (2.5s): close-out: two found" {
		t.Fatalf("result done = %v", got)
	}
	long := strings.Repeat("x", 100)
	if got := p.processLine(`{"type":"result","duration_ms":2500,"result":"` + long + `"}`); got[0] != "[0s] [result] Done (2.5s): "+strings.Repeat("x", 79)+"\u2026" {
		t.Fatalf("long result done = %v", got)
	}
	if got := p.processLine(`{"type":"result","duration_ms":2500}`); got[0] != "[0s] [result] Done (2.5s)" {
		t.Fatalf("textless result done = %v", got)
	}
	if got := p.processLine(`{"type":"result","is_error":true,"duration_ms":800,"result":"nope"}`); got[0] != "[0s] [result] Failed (800ms): nope" {
		t.Fatalf("result failed = %v", got)
	}
}

func TestCondenseSubagentLines(t *testing.T) {
	p := newStreamProcessor(constClock(time.Unix(1000, 0)))
	p.processLine(`{"type":"system","subtype":"task_started","task_id":"a1","description":"code-writer"}`)
	prog := p.processLine(`{"type":"system","subtype":"task_progress","task_id":"a1","description":"working","usage":{"tool_uses":3}}`)
	if len(prog) != 1 || prog[0] != "[0s] [subagent: code-writer] [progress] working (3 tools)" {
		t.Fatalf("progress = %v", prog)
	}
	note := p.processLine(`{"type":"system","subtype":"task_notification","task_id":"a1","status":"completed","usage":{"duration_ms":1500,"tool_uses":4}}`)
	if len(note) != 1 || note[0] != "[0s] [subagent: code-writer] [agent] completed (1.5s, 4 tools)" {
		t.Fatalf("notification = %v", note)
	}
}

func TestCondenseBlankAndUnknownIgnored(t *testing.T) {
	p := newStreamProcessor(constClock(time.Unix(1000, 0)))
	if got := p.processLine("   "); got != nil {
		t.Errorf("blank line = %v, want nil", got)
	}
	if got := p.processLine("not json"); got != nil {
		t.Errorf("non-json = %v, want nil", got)
	}
	if got := p.processLine(`{"type":"stream_event"}`); got != nil {
		t.Errorf("unknown type = %v, want nil", got)
	}
}

func TestElapsedStamps(t *testing.T) {
	base := time.Unix(2000, 0)
	times := []time.Time{base, base, base.Add(5 * time.Second), base.Add(65 * time.Second)}
	i := 0
	clock := func() time.Time {
		tt := times[i]
		if i < len(times)-1 {
			i++
		}
		return tt
	}
	p := newStreamProcessor(clock)
	if got := p.elapsed(); got != "[0s]" { // first: start=base, now=base
		t.Errorf("elapsed #1 = %q, want [0s]", got)
	}
	if got := p.elapsed(); got != "[5s]" {
		t.Errorf("elapsed #2 = %q, want [5s]", got)
	}
	if got := p.elapsed(); got != "[1m05s]" {
		t.Errorf("elapsed #3 = %q, want [1m05s]", got)
	}
}

func TestToolDescription(t *testing.T) {
	cases := []struct {
		name string
		inp  map[string]any
		want string
	}{
		{"Bash", map[string]any{"command": "ls -la"}, "ls -la"},
		{"Bash", map[string]any{"description": "list"}, "list"},
		{"Read", map[string]any{"file_path": "/x/y/main.go"}, "main.go"},
		{"Read", map[string]any{"file_path": "/x/main.go", "offset": float64(10), "limit": float64(5)}, "main.go (lines 10-14)"},
		{"Read", map[string]any{"file_path": "/x/main.go", "limit": float64(5)}, "main.go (lines 1-5)"},
		{"Grep", map[string]any{"pattern": "TODO", "path": "/x/main.go"}, `"TODO" in main.go`},
		{"Grep", map[string]any{"pattern": "TODO"}, `"TODO"`},
		{"Edit", map[string]any{"file_path": "/x/main.go"}, "main.go"},
		{"Agent", map[string]any{"description": "review"}, "review"},
		{"Agent", map[string]any{}, "subagent"},
		{"Task", map[string]any{}, "Task"},
	}
	for _, c := range cases {
		if got := toolDescription(c.name, c.inp); got != c.want {
			t.Errorf("toolDescription(%s,%v) = %q, want %q", c.name, c.inp, got, c.want)
		}
	}
}

func TestTruncate(t *testing.T) {
	if got := truncate("a\nb  ", 80); got != "a b" {
		t.Errorf("truncate newline/trim = %q", got)
	}
	long := "0123456789"
	if got := truncate(long, 5); got != "0123…" {
		t.Errorf("truncate long = %q, want 0123…", got)
	}
}
