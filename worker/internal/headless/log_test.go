package headless

import (
	"os"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

func TestLogStoreAppendReadLinesOffsets(t *testing.T) {
	useStateDir(t)
	l, err := newLogStore("claude")
	if err != nil {
		t.Fatalf("newLogStore: %v", err)
	}
	var size int64
	for _, ln := range []string{"abc", "de"} {
		n, err := l.append(ln)
		if err != nil {
			t.Fatalf("append: %v", err)
		}
		size += int64(n)
	}
	// "abc\n" = 4 bytes → offset 4; "de\n" = 3 bytes → offset 7.
	lines, err := l.readLines(0, size)
	if err != nil {
		t.Fatalf("readLines: %v", err)
	}
	if len(lines) != 2 ||
		lines[0].text != "abc" || lines[0].offset != 4 ||
		lines[1].text != "de" || lines[1].offset != 7 {
		t.Fatalf("readLines = %+v, want [{abc 4} {de 7}]", lines)
	}
	// Partial-range read from a mid-file offset resumes exactly.
	rest, _ := l.readLines(4, size)
	if len(rest) != 1 || rest[0].text != "de" || rest[0].offset != 7 {
		t.Fatalf("partial readLines = %+v, want [{de 7}]", rest)
	}
}

func TestLogStoreHeadTail(t *testing.T) {
	useStateDir(t)
	l, _ := newLogStore("claude")
	for _, ln := range []string{"one", "two", "three"} {
		if _, err := l.append(ln); err != nil {
			t.Fatalf("append: %v", err)
		}
	}
	if got, _ := l.headTail(0, 0); len(got) != 3 {
		t.Errorf("all = %v, want 3 lines", got)
	}
	if got, _ := l.headTail(2, 0); len(got) != 2 || got[0] != "one" || got[1] != "two" {
		t.Errorf("head=2 = %v, want [one two]", got)
	}
	if got, _ := l.headTail(0, 1); len(got) != 1 || got[0] != "three" {
		t.Errorf("tail=1 = %v, want [three]", got)
	}
}

// Message lines stay out of get_log's read, and head/tail count condensed lines alone.
func TestLogStoreHeadTailLeavesMessageLinesOut(t *testing.T) {
	useStateDir(t)
	l, _ := newLogStore("claude")
	message := messageLine(messageRecord{Text: "whole", Final: true, Turn: 1})
	for _, ln := range []string{message, "one", message, "two", message} {
		if _, err := l.append(ln); err != nil {
			t.Fatalf("append: %v", err)
		}
	}
	if got, _ := l.headTail(0, 0); len(got) != 2 || got[0] != "one" || got[1] != "two" {
		t.Errorf("all = %v, want [one two]", got)
	}
	if got, _ := l.headTail(1, 0); len(got) != 1 || got[0] != "one" {
		t.Errorf("head=1 = %v, want [one]", got)
	}
	if got, _ := l.headTail(0, 1); len(got) != 1 || got[0] != "two" {
		t.Errorf("tail=1 = %v, want [two]", got)
	}
}

func TestLogStoreEmpty(t *testing.T) {
	useStateDir(t)
	l, _ := newLogStore("claude")
	if got, _ := l.headTail(0, 0); got != nil {
		t.Errorf("empty log headTail = %v, want nil", got)
	}
}

// TestSweepLogsDeletesOrphansLeavesRegistry proves the boot sweep clears the headless-log subdir
// (orphans from before a pod restart) while leaving the sibling runtime-state.json in the state-dir
// root untouched.
func TestSweepLogsDeletesOrphansLeavesRegistry(t *testing.T) {
	useStateDir(t)
	// A durable registry in the state-dir ROOT (the sweep must never touch it).
	if err := session.WriteRegistry(contracts.RuntimeState{
		Sessions: []contracts.SessionEntry{{Name: "claude"}},
	}); err != nil {
		t.Fatalf("WriteRegistry: %v", err)
	}
	// Orphan logs and raw files in the dedicated subdir.
	for _, name := range []string{"claude", "claude-2"} {
		if _, err := newLogStore(name); err != nil {
			t.Fatalf("newLogStore: %v", err)
		}
		if _, err := newRawStore(name); err != nil {
			t.Fatalf("newRawStore: %v", err)
		}
	}

	if err := SweepLogs(); err != nil {
		t.Fatalf("SweepLogs: %v", err)
	}

	entries, err := os.ReadDir(session.HeadlessLogDir())
	if err != nil {
		t.Fatalf("ReadDir headless-logs: %v", err)
	}
	if len(entries) != 0 {
		t.Errorf("sweep left %d headless logs, want 0", len(entries))
	}
	// The registry in the root survives, still parseable.
	if _, err := os.Stat(session.RegistryPath()); err != nil {
		t.Errorf("sweep touched the registry: %v", err)
	}
	if got := session.ReadRegistry(); len(got.Sessions) != 1 || got.Sessions[0].Name != "claude" {
		t.Errorf("registry after sweep = %+v, want the seeded claude row intact", got)
	}
}

func TestSweepLogsMissingDirIsNoOp(t *testing.T) {
	useStateDir(t)
	if err := SweepLogs(); err != nil {
		t.Errorf("SweepLogs on a missing subdir should be a no-op, got %v", err)
	}
}
