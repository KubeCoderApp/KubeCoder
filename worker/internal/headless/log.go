package headless

import (
	"io"
	"os"
	"path/filepath"
	"strings"

	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// logStore is one of a session's two on-disk files (slice 075): the condensed log, or the raw file.
// The condensed log is the file the default response stream replays from by byte offset and get_log
// reads head/tail; beside the condensed lines it holds one message line per settled assistant
// message (message.go). The raw file holds the turns' stdout lines as `claude` printed them, less the
// main thread's lines of the nudge's own turn (turnTracker.observeLine), with offsets of its own.
// Neither is a ring buffer — each accumulates across turns so offsets are monotonic and a
// reconnecting reader always resumes exactly; the 1h reaper (and end) deletes both. Not internally
// locked — every access is under the engine mutex, which also guards the session's cached byte
// sizes.
type logStore struct {
	path string
}

// newLogStore returns a session's condensed log and newRawStore its raw file, each under the
// dedicated headless-log subdir and created empty so a read on a never-sent session reads cleanly.
func newLogStore(name string) (*logStore, error) { return createStore(name + ".log") }

func newRawStore(name string) (*logStore, error) { return createStore(name + ".raw") }

func createStore(file string) (*logStore, error) {
	dir := session.HeadlessLogDir()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return nil, err
	}
	p := filepath.Join(dir, file)
	f, err := os.OpenFile(p, os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return nil, err
	}
	if err := f.Close(); err != nil {
		return nil, err
	}
	return &logStore{path: p}, nil
}

// append writes one line (plus a newline) and returns the bytes written, so the caller advances the
// file's cached byte size (== the latest offset).
func (l *logStore) append(line string) (int, error) {
	f, err := os.OpenFile(l.path, os.O_APPEND|os.O_WRONLY|os.O_CREATE, 0o644)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	return f.Write([]byte(line + "\n"))
}

// lineAt is one log line paired with the file byte offset AFTER it (what a LogEvent or MessageEvent
// carries; a reconnecting reader passes it back as its resume offset).
type lineAt struct {
	text   string
	offset int64
}

// readLines returns the complete lines in the byte range [from, to) with their post-line offsets.
// Because appends are whole `line\n` units and `to` is always a size snapshot at a line boundary,
// every line in range is complete (a trailing partial, defensively, is left for the next read).
func (l *logStore) readLines(from, to int64) ([]lineAt, error) {
	if to <= from {
		return nil, nil
	}
	f, err := os.Open(l.path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	buf := make([]byte, to-from)
	n, err := f.ReadAt(buf, from)
	if err != nil && err != io.EOF {
		return nil, err
	}
	return splitLines(buf[:n], from), nil
}

// splitLines splits a byte buffer into complete newline-terminated lines, tagging each with the
// absolute file offset just past its newline (base + bytes consumed).
func splitLines(buf []byte, base int64) []lineAt {
	var out []lineAt
	pos := 0
	for {
		nl := indexByte(buf[pos:], '\n')
		if nl < 0 {
			break // trailing partial (none in practice) — left for the next read
		}
		text := string(buf[pos : pos+nl])
		pos += nl + 1
		out = append(out, lineAt{text: text, offset: base + int64(pos)})
	}
	return out
}

func indexByte(b []byte, c byte) int {
	for i := range b {
		if b[i] == c {
			return i
		}
	}
	return -1
}

// headTail reads the whole condensed log and returns at most head condensed lines from the start
// (when head > 0), else at most tail from the end (when tail > 0), else every one. Message lines are
// left out before counting. A missing file reads as no lines (a never-appended session).
func (l *logStore) headTail(head, tail int) ([]string, error) {
	data, err := os.ReadFile(l.path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}
	trimmed := strings.TrimSuffix(string(data), "\n")
	if trimmed == "" {
		return nil, nil
	}
	var lines []string
	for _, line := range strings.Split(trimmed, "\n") {
		if !isMessageLine(line) {
			lines = append(lines, line)
		}
	}
	switch {
	case head > 0 && head < len(lines):
		return lines[:head], nil
	case tail > 0 && tail < len(lines):
		return lines[len(lines)-tail:], nil
	default:
		return lines, nil
	}
}

// remove deletes the file (end / reap teardown). A missing file is not an error.
func (l *logStore) remove() error {
	if err := os.Remove(l.path); err != nil && !os.IsNotExist(err) {
		return err
	}
	return nil
}

// SweepLogs deletes every file in the dedicated headless-log subdir. It is the boot orphan-sweep:
// headless state is process-lifetime and never survives a pod restart, so on boot any file in that
// subdir has no live in-memory session by definition and is deleted. It targets ONLY the subdir —
// never the state-dir root, whose sole durable occupant is runtime-state.json — so it can never
// touch or race the durable registry. A missing subdir is a no-op.
func SweepLogs() error {
	dir := session.HeadlessLogDir()
	entries, err := os.ReadDir(dir)
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	for _, e := range entries {
		if err := os.RemoveAll(filepath.Join(dir, e.Name())); err != nil {
			return err
		}
	}
	return nil
}
