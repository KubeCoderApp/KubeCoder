package headless

import (
	"bytes"
	"fmt"
	"io"
	"os"
	"slices"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// linesIn is every line eachLine hands out over [from, to).
func linesIn(t *testing.T, l *logStore, from, to int64) []lineAt {
	t.Helper()
	var lines []lineAt
	if err := l.eachLine(from, to, func(la lineAt) bool { lines = append(lines, la); return true }); err != nil {
		t.Fatalf("eachLine: %v", err)
	}
	return lines
}

func TestLogStoreAppendEachLineOffsets(t *testing.T) {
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
	if lines := linesIn(t, l, 0, size); !slices.Equal(lines, []lineAt{{"abc", 4}, {"de", 7}}) {
		t.Fatalf("eachLine = %+v, want [{abc 4} {de 7}]", lines)
	}
	// Partial-range read from a mid-file offset resumes exactly.
	if rest := linesIn(t, l, 4, size); !slices.Equal(rest, []lineAt{{"de", 7}}) {
		t.Fatalf("partial eachLine = %+v, want [{de 7}]", rest)
	}
	if none := linesIn(t, l, size, size); none != nil {
		t.Fatalf("empty-range eachLine = %+v, want none", none)
	}
}

// eachLine stops at the first line fn declines.
func TestEachLineStopsWhenFnDeclines(t *testing.T) {
	body := []byte("a\nb\nc\n")
	var got []string
	err := eachLineIn(bytes.NewReader(body), 0, int64(len(body)), func(la lineAt) bool {
		got = append(got, la.text)
		return la.text != "b"
	})
	if err != nil || !slices.Equal(got, []string{"a", "b"}) {
		t.Fatalf("eachLineIn = %q, %v; want a and b, then stop", got, err)
	}
}

// readSizes is an io.ReaderAt that records the size of every read asked of it.
type readSizes struct {
	r     io.ReaderAt
	sizes []int
}

func (r *readSizes) ReadAt(p []byte, off int64) (int, error) {
	r.sizes = append(r.sizes, len(p))
	return r.r.ReadAt(p, off)
}

// A range many chunks long is read a chunk at a time — never whole — and a line three chunks long
// still comes out whole, in one piece, between the lines around it.
func TestEachLineReadsInBoundedChunks(t *testing.T) {
	var body bytes.Buffer
	var want []lineAt
	add := func(line string) {
		body.WriteString(line + "\n")
		want = append(want, lineAt{line, int64(body.Len())})
	}
	for i := 0; body.Len() < 8*streamReadChunk; i++ {
		add(fmt.Sprintf(`{"type":"stream_event","n":%d}`, i))
	}
	add(strings.Repeat("x", 3*streamReadChunk))
	for i := 0; i < 100; i++ {
		add(fmt.Sprintf(`{"type":"assistant","n":%d}`, i))
	}

	r := &readSizes{r: bytes.NewReader(body.Bytes())}
	var got []lineAt
	if err := eachLineIn(r, 0, int64(body.Len()), func(la lineAt) bool { got = append(got, la); return true }); err != nil {
		t.Fatalf("eachLineIn: %v", err)
	}
	if !slices.Equal(got, want) {
		t.Fatalf("eachLineIn handed %d lines, want %d, each with its post-line offset", len(got), len(want))
	}
	if len(r.sizes) < body.Len()/streamReadChunk {
		t.Errorf("%d reads for %d bytes, want one per chunk at least", len(r.sizes), body.Len())
	}
	for _, n := range r.sizes {
		if n > streamReadChunk {
			t.Fatalf("a read asked for %d bytes, more than a chunk (%d)", n, streamReadChunk)
		}
	}
}

// A line as long as the engine's stdout reader takes from `claude` comes back from the file whole.
func TestEachLineCarriesALineAtTheReadersCap(t *testing.T) {
	useStateDir(t)
	long := `{"type":"stream_event","text":"` + strings.Repeat("y", 16*1024*1024-34) + `"}`
	read := make(chan string, 2)
	streamLines(strings.NewReader(long+"\nafter\n"), read)
	if got := <-read; got != long {
		t.Fatalf("the stdout reader cut a %d-byte line to %d bytes", len(long), len(got))
	}

	l, err := newRawStore("claude")
	if err != nil {
		t.Fatalf("newRawStore: %v", err)
	}
	var size int64
	for _, line := range []string{"before", long, "after"} {
		n, err := l.append(line)
		if err != nil {
			t.Fatalf("append: %v", err)
		}
		size += int64(n)
	}
	lines := linesIn(t, l, 0, size)
	if len(lines) != 3 || lines[1].text != long || lines[1].offset != int64(len("before\n")+len(long)+1) || lines[2].text != "after" {
		t.Fatalf("eachLine handed %d lines, want before, the %d-byte line whole, after", len(lines), len(long))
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
