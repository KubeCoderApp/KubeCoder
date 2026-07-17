package session

import (
	"bufio"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
)

// summarizer derives a short, best-effort /resume-style hint for a tracked session from its
// recorded sessionId + cwd. It is an injectable seam so the manager's summary-enriched view
// paths (ListLocal/Get) can call it while tests inject a fake that never reads real files.
//
// The contract is deliberately forgiving: Summarize returns *string and MUST return nil on any
// miss (empty sessionId, no transcript, a read or parse error) — it never errors and never
// panics. summary is optional by contract (SessionView.Summary is omitempty); the surface-③
// list never calls a summarizer, so the pod-IP list stays summary-absent.
type summarizer interface {
	// Summarize returns a short hint for the named session, or nil when none is cheaply
	// available. name is the registry name (carried for logging/symmetry); sessionId + cwd
	// locate the transcript.
	Summarize(name, sessionId, cwd string) *string
}

// summaryMaxLen bounds the returned hint so a localhost view never carries a wall of transcript
// text (the summary is a short hint, not the transcript dumped wholesale — §11 security).
const summaryMaxLen = 200

// summaryTailBytes bounds how much of the transcript the summarizer reads: only the last ~N KB.
// It is sized generously so the last-good record of a normal transcript is comfortably inside the
// window, yet a multi-MB transcript never triggers a full-file scan. The read is bounded by this
// constant regardless of the file's total size.
const summaryTailBytes = 128 * 1024

// transcriptSummarizer is the production summarizer: it locates Claude's transcript at
// <Home>/.claude/projects/<encoded-cwd>/<sessionId>.jsonl (D041 — transcripts are keyed by the
// ABSOLUTE cwd Claude launches from) and derives a short hint from the tail of the file. It is
// best-effort: any miss returns nil. No new dependency and no full-file scan — it reads only the
// last summaryTailBytes of the one transcript file and parses the records in that bounded window.
//
// The registry stores the canonical ABSOLUTE cwd (D081) — the same absolute path Claude launches
// from and keys its transcript dir off (D041) — so the summarizer encodes the recorded cwd
// VERBATIM with no WorkRoot resolution.
type transcriptSummarizer struct {
	home string
}

// newTranscriptSummarizer builds the production summarizer rooted at the config's Home.
func newTranscriptSummarizer(cfg *config.Config) *transcriptSummarizer {
	return &transcriptSummarizer{home: cfg.Home}
}

// transcriptPath returns the absolute transcript path for the given sessionId + absolute cwd under
// the given home, following Claude's ~/.claude/projects/<encoded-cwd>/<session-id>.jsonl
// convention (D041). The recorded cwd is already the absolute launch cwd, so it is encoded
// VERBATIM (no WorkRoot join — that would double-root e.g. /work + /work/proj -> /work/work/proj).
// It is the SINGLE place the transcript location is resolved, reached only through
// scanTranscriptTail — the one reader BOTH consumers (the summarizer's hint and the last-activity
// derivation) share, so the two can never disagree about where a transcript lives.
func transcriptPath(home, sessionId, cwd string) string {
	return filepath.Join(home, ".claude", "projects", encodeCwd(cwd), sessionId+".jsonl")
}

// encodeCwd mirrors Claude's project-dir encoding of an absolute cwd: every character that is
// not a path-safe component (the path separators and the dots) is replaced with a dash, so
// "/work/proj" -> "-work-proj". Pinned to one helper (the summarizer's only encoding site).
// LV-02: the exact scheme (slash/dot handling) is unverified against a real transcript dir —
// confirm against a live pod's ~/.claude/projects/ layout.
func encodeCwd(cwd string) string {
	r := strings.NewReplacer("/", "-", ".", "-")
	return r.Replace(cwd)
}

// scanTranscriptTail reads only the last summaryTailBytes of the located transcript and hands every
// successfully-parsed record to visit, in file order. It is the SINGLE transcript reader: both
// consumers — the summarizer's hint (Summarize) and the last-activity derivation
// (lastactivity.go) — go through it, so there is one tail read, one parse, and one D041 path
// resolution rather than two readers that could drift apart.
//
// When the file exceeds the window it seeks to size-window and drops the (likely partial) leading
// line so the parse starts on a record boundary; a file within the window is read from the start.
// It TOLERATES a partial/truncated final line: the SessionStart hook (or Claude) may be appending
// to the .jsonl while the worker reads it, so an unparseable line is simply skipped — visit only
// ever sees records that parsed. Because the read is bounded by summaryTailBytes, the cost is
// bounded regardless of the transcript's total size. It never errors and never panics: every miss
// (empty sessionId, no transcript, an unreadable file, a window with no complete record) simply
// yields no visits, and each consumer renders that as its own documented fallback.
func scanTranscriptTail(home, sessionId, cwd string, visit func(rec transcriptRecord)) {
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
	if info.Size() > summaryTailBytes {
		if _, err := f.Seek(info.Size()-summaryTailBytes, io.SeekStart); err != nil {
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
			var rec transcriptRecord
			if json.Unmarshal([]byte(line), &rec) == nil {
				visit(rec)
			}
		}
		if err != nil {
			break
		}
	}
}

// Summarize returns the last good /resume-style hint from the transcript's bounded tail window, or
// nil on any miss (empty sessionId, no transcript, a read or parse error, no usable text). It reads
// through the shared scanTranscriptTail, so it never errors and never panics.
func (s *transcriptSummarizer) Summarize(name, sessionId, cwd string) *string {
	var best *string
	scanTranscriptTail(s.home, sessionId, cwd, func(rec transcriptRecord) {
		if hint := hintFromRecord(rec); hint != nil {
			best = hint
		}
	})
	return best
}

// transcriptRecord is the minimal projection of a transcript .jsonl record. A record carries a
// typed message; user/assistant turns carry text content; a MESSAGE record also carries a
// `timestamp` (which is what tells it apart from a bookkeeping record — see lastactivity.go). Only
// the fields we use are declared (unknown fields are ignored), so a forward-compatible transcript
// shape never breaks the parse.
type transcriptRecord struct {
	Type      string `json:"type"`
	Summary   string `json:"summary"`
	Timestamp string `json:"timestamp"`
	Message   struct {
		Role    string          `json:"role"`
		Content json.RawMessage `json:"content"`
	} `json:"message"`
}

// hintFromRecord returns a short hint for one parsed transcript record, or nil when it carries no
// usable text. Never panics.
func hintFromRecord(rec transcriptRecord) *string {
	// A "summary" record (Claude's /resume index) is the best hint when present.
	if rec.Summary != "" {
		return clip(rec.Summary)
	}
	if text := textFromContent(rec.Message.Content); text != "" {
		return clip(text)
	}
	return nil
}

// textFromContent extracts the first text fragment from a message content field, which is
// either a plain string or an array of typed blocks ({"type":"text","text":...}). Returns ""
// when no text is present.
func textFromContent(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var asString string
	if err := json.Unmarshal(raw, &asString); err == nil {
		return asString
	}
	var blocks []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if err := json.Unmarshal(raw, &blocks); err == nil {
		for _, b := range blocks {
			if b.Text != "" {
				return b.Text
			}
		}
	}
	return ""
}

// clip trims a hint to a single line bounded by summaryMaxLen and returns it as a *string
// (nil when the trimmed text is empty). The truncation is rune-safe: it caps at summaryMaxLen
// runes (not bytes) so a multibyte UTF-8 rune is never split into a broken replacement char.
func clip(s string) *string {
	s = strings.TrimSpace(strings.ReplaceAll(s, "\n", " "))
	if s == "" {
		return nil
	}
	if utf8.RuneCountInString(s) > summaryMaxLen {
		s = strings.TrimSpace(string([]rune(s)[:summaryMaxLen]))
	}
	return &s
}
