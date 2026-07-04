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

// defaultSummaryTailWindowBytes bounds how much of a transcript's TAIL Summarize actually reads —
// a generous fixed window comfortably covering many recent short JSON-line records, chosen so
// every existing test fixture (far under this size) is unaffected by construction. Producing a
// summary must not scan a whole multi-MB transcript on the hot path (WK-08).
const defaultSummaryTailWindowBytes = 256 * 1024

// transcriptSummarizer is the production summarizer: it locates Claude's transcript at
// <Home>/.claude/projects/<encoded-cwd>/<sessionId>.jsonl (D041 — transcripts are keyed by the
// ABSOLUTE cwd Claude launches from) and derives a short hint from a BOUNDED read of the file's
// tail (at most tailWindowBytes), never the whole file. It is best-effort: any miss returns nil.
//
// The registry stores the canonical ABSOLUTE cwd (D081) — the same absolute path Claude launches
// from and keys its transcript dir off (D041) — so the summarizer encodes the recorded cwd
// VERBATIM with no WorkRoot resolution.
type transcriptSummarizer struct {
	home string
	// tailWindowBytes bounds how many bytes from the END of the transcript are read (defaults to
	// defaultSummaryTailWindowBytes). Overridable in tests so the bounded-window behavior is
	// provable without a multi-hundred-KB fixture.
	tailWindowBytes int64
}

// newTranscriptSummarizer builds the production summarizer rooted at the config's Home, with the
// default tail window.
func newTranscriptSummarizer(cfg *config.Config) *transcriptSummarizer {
	return &transcriptSummarizer{home: cfg.Home, tailWindowBytes: defaultSummaryTailWindowBytes}
}

// transcriptPath returns the absolute transcript path for the given sessionId + absolute cwd under
// the configured home, following Claude's ~/.claude/projects/<encoded-cwd>/<session-id>.jsonl
// convention (D041). The recorded cwd is already the absolute launch cwd, so it is encoded
// VERBATIM (no WorkRoot join — that would double-root e.g. /work + /work/proj -> /work/work/proj).
// It is the SINGLE place the cwd encoding lives so it stays consistent.
func (s *transcriptSummarizer) transcriptPath(sessionId, cwd string) string {
	return filepath.Join(s.home, ".claude", "projects", encodeCwd(cwd), sessionId+".jsonl")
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

// Summarize reads a BOUNDED window from the tail of the located transcript (at most
// tailWindowBytes bytes — never the whole file) and returns the last good /resume-style hint, or
// nil on any miss. It TOLERATES a partial/truncated final line: the SessionStart hook (or Claude)
// may be appending to the .jsonl while the worker reads it, so an unparseable trailing line is
// skipped and the parse falls back to the last good record. When the file is larger than the
// window, the seek lands at an arbitrary byte (not necessarily a line boundary), so the first
// scanned line — a possibly partial/garbage leading fragment — is ALSO discarded unconditionally,
// mirroring the existing tolerance for a truncated trailing line but applied to the new truncated
// leading fragment. It never errors and never panics.
func (s *transcriptSummarizer) Summarize(name, sessionId, cwd string) *string {
	if sessionId == "" {
		return nil
	}
	f, err := os.Open(s.transcriptPath(sessionId, cwd))
	if err != nil {
		return nil
	}
	defer f.Close()

	info, err := f.Stat()
	if err != nil {
		return nil
	}
	discardFirst := false
	if info.Size() > s.tailWindowBytes {
		if _, err := f.Seek(info.Size()-s.tailWindowBytes, io.SeekStart); err != nil {
			return nil
		}
		discardFirst = true
	}

	// Walk the (bounded) window keeping the last successfully-parsed hint. This is an O(window)
	// scan of one file's tail, not a directory scan and not a whole-file scan. The final line may
	// be a half-written record (concurrent append) — json.Unmarshal simply fails on it and we
	// skip it, keeping the last good hint.
	var best *string
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 0, 64*1024), 1<<20)
	for sc.Scan() {
		if discardFirst {
			discardFirst = false
			continue
		}
		line := strings.TrimSpace(sc.Text())
		if line == "" {
			continue
		}
		if hint := hintFromRecord(line); hint != nil {
			best = hint
		}
	}
	// A scanner error (e.g. a line longer than the buffer) is a miss, not a failure: fall back
	// to whatever we parsed before it.
	return best
}

// transcriptRecord is the minimal projection of a transcript .jsonl record the summarizer
// reads. A record carries a typed message; user/assistant turns carry text content. Only the
// fields we use are declared (unknown fields are ignored), so a forward-compatible transcript
// shape never breaks the parse.
type transcriptRecord struct {
	Type    string `json:"type"`
	Summary string `json:"summary"`
	Message struct {
		Role    string          `json:"role"`
		Content json.RawMessage `json:"content"`
	} `json:"message"`
}

// hintFromRecord parses one transcript line and returns a short hint, or nil if the line is
// unparseable (a truncated trailing record) or carries no usable text. Never panics.
func hintFromRecord(line string) *string {
	var rec transcriptRecord
	if err := json.Unmarshal([]byte(line), &rec); err != nil {
		return nil
	}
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
