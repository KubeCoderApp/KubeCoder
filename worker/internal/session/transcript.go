package session

import (
	"bufio"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
)

// transcriptTailBytes bounds how much of the transcript scanTranscriptTail reads: only the last
// ~N KB. It is sized generously so the last-good record of a normal transcript is comfortably
// inside the window, yet a multi-MB transcript never triggers a full-file scan. The read is
// bounded by this constant regardless of the file's total size. The title derivation does NOT go
// through this window — the value it needs can sit anywhere in the file, so it reads the whole
// file behind its own mtime+size cache (title.go).
const transcriptTailBytes = 128 * 1024

// transcriptPath returns the absolute transcript path for the given sessionId + absolute cwd under
// the given home, following Claude's ~/.claude/projects/<encoded-cwd>/<session-id>.jsonl
// convention (D041). The recorded cwd is already the absolute launch cwd, so it is encoded
// VERBATIM (no WorkRoot join — that would double-root e.g. /work + /work/proj -> /work/work/proj).
// It is the SINGLE place the transcript location is resolved, shared by both readers — the
// bounded tail scan (scanTranscriptTail, the last-activity derivation) and the title derivation's
// whole-file read (title.go) — so the two can never disagree about where a transcript lives.
func transcriptPath(home, sessionId, cwd string) string {
	return filepath.Join(home, ".claude", "projects", encodeCwd(cwd), sessionId+".jsonl")
}

// encodeCwd mirrors Claude's project-dir encoding of an absolute cwd: every character that is
// not a path-safe component (the path separators and the dots) is replaced with a dash, so
// "/work/proj" -> "-work-proj". Pinned to one helper (the single encoding site).
// Confirmed against a live pod's ~/.claude/projects/ layout: -work-KubeCoder <-> /work/KubeCoder
// and -home-ubuntu--cache <-> /home/ubuntu/.cache.
func encodeCwd(cwd string) string {
	r := strings.NewReplacer("/", "-", ".", "-")
	return r.Replace(cwd)
}

// scanTranscriptTail reads only the last transcriptTailBytes of the located transcript and hands
// every record that parses as R to visit, in file order. It is the single bounded tail reader,
// consumed by the last-activity derivation (lastactivity.go) and the nudge exclusion's own-turn scan
// (nudgeexclusion.go), each through its own projection; the title derivation reads the whole file
// through its own cached path instead (title.go), sharing only transcriptPath.
//
// When the file exceeds the window it seeks to size-window and drops the (likely partial) leading
// line so the parse starts on a record boundary; a file within the window is read from the start.
// It TOLERATES a partial/truncated final line: the SessionStart hook (or Claude) may be appending
// to the .jsonl while the worker reads it, so an unparseable line is simply skipped — visit only
// ever sees records that parsed. Because the read is bounded by transcriptTailBytes, the cost is
// bounded regardless of the transcript's total size. It never errors and never panics: every miss
// (empty sessionId, no transcript, an unreadable file, a window with no complete record) simply
// yields no visits, and the consumer renders that as its own documented fallback.
func scanTranscriptTail[R any](home, sessionId, cwd string, visit func(rec R)) {
	if sessionId == "" {
		return
	}
	f, err := os.Open(transcriptPath(home, sessionId, cwd))
	if err != nil {
		return
	}
	defer f.Close()

	info, err := f.Stat()
	if err != nil {
		return
	}
	// When the file is larger than the window, read only the tail: seek to size-window and drop the
	// partial leading line (we landed mid-record). A file within the window is read whole from 0.
	truncatedLeading := false
	if info.Size() > transcriptTailBytes {
		if _, err := f.Seek(info.Size()-transcriptTailBytes, io.SeekStart); err != nil {
			return
		}
		truncatedLeading = true
	}

	reader := bufio.NewReader(f)
	if truncatedLeading {
		// Drop the partial leading line so parsing starts on a record boundary. If the window holds
		// no newline at all (one giant line), there is no complete record -> no visits.
		if _, err := reader.ReadString('\n'); err != nil {
			return
		}
	}

	// Parse forward. ReadString returns the final newline-less line together with io.EOF, so a
	// half-written trailing record (concurrent append) is still handed to the parse once — it fails
	// to unmarshal and is skipped, leaving the consumer on the last good record.
	for {
		raw, err := reader.ReadString('\n')
		if line := strings.TrimSpace(raw); line != "" {
			var rec R
			if json.Unmarshal([]byte(line), &rec) == nil {
				visit(rec)
			}
		}
		if err != nil {
			break
		}
	}
}

// transcriptRecord is the last-activity derivation's projection of one transcript .jsonl record. A
// MESSAGE record carries a `timestamp`; a bookkeeping record carries none — which is what tells
// them apart (see lastactivity.go). Only the field the consumer reads is declared (unknown fields
// are ignored), so a forward-compatible transcript shape never breaks the parse.
type transcriptRecord struct {
	Timestamp string `json:"timestamp"`
}
