package session

import (
	"bufio"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
)

// testAbsCwd is the canonical ABSOLUTE cwd the registry now stores (D081) — the same absolute
// path Claude launches from and keys its transcript dir off (D041). The summarizer is fed this
// value VERBATIM and must encode it with no WorkRoot resolution (V20: no double-join).
const testAbsCwd = "/work/proj"

// writeTranscriptAt writes a .jsonl transcript for sessionId under the INDEPENDENTLY-derived
// D041 transcript dir for absCwd (NOT via the summarizer's own transcriptPath), pre-creating the
// encoded project dir. Deriving the path here — not from the code under test — is what makes the
// path/cwd assertions NON-tautological: the test fails if the summarizer encodes the wrong cwd
// (e.g. a re-introduced WorkRoot join would look under encodeCwd("/work/work/proj") and miss).
func writeTranscriptAt(t *testing.T, home, absCwd, sessionId, body string) string {
	t.Helper()
	p := filepath.Join(home, ".claude", "projects", encodeCwd(absCwd), sessionId+".jsonl")
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	return p
}

// newTestSummarizer builds a production summarizer over a temp home (NO WorkRoot wiring — the
// summarizer no longer holds a work root; V20), returning it alongside the home so tests can place
// fixtures at the independently-derived path.
func newTestSummarizer(t *testing.T) (*transcriptSummarizer, string) {
	t.Helper()
	home := t.TempDir()
	return newTranscriptSummarizer(&config.Config{Home: home}), home
}

// TS-03-05: no transcript file -> nil, no error, no panic.
func TestSummarizerNoTranscript(t *testing.T) {
	s, _ := newTestSummarizer(t)
	if got := s.Summarize("claude", "sess-1", testAbsCwd); got != nil {
		t.Fatalf("Summarize with no transcript = %q, want nil", *got)
	}
}

// Empty sessionId is a miss (no transcript locatable).
func TestSummarizerEmptySessionId(t *testing.T) {
	s, _ := newTestSummarizer(t)
	if got := s.Summarize("claude", "", testAbsCwd); got != nil {
		t.Fatalf("Summarize with empty sessionId = %q, want nil", *got)
	}
}

// TS-03-01 (V20/RE-05): the registry now stores the canonical ABSOLUTE cwd ("/work/proj"); the
// summarizer encodes it VERBATIM, with NO WorkRoot resolution. The fixture is written at the
// independently-derived absolute path (encodeCwd("/work/proj") -> -work-proj); a re-introduced
// double-join (filepath.Join("/work","/work/proj") = "/work/work/proj") would encode to a
// different (non-existent) dir and return nil, failing this test. This is the non-tautological
// guard against the V20 double-join regression.
func TestSummarizerResolvesAbsoluteCwdVerbatim(t *testing.T) {
	s, home := newTestSummarizer(t)
	body := `{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"resolved via the absolute launch cwd"}]}}
`
	// Fixture lives at the absolute-cwd transcript dir (what Claude writes); the summarizer is fed
	// the SAME absolute cwd and must encode it once (no join either side).
	writeTranscriptAt(t, home, testAbsCwd, "sess-1", body)
	got := s.Summarize("claude", "sess-1", testAbsCwd)
	if got == nil {
		t.Fatal("Summarize fed the absolute cwd = nil; want the hint at the absolute D041 transcript dir (no double-join)")
	}
	if *got != "resolved via the absolute launch cwd" {
		t.Fatalf("hint = %q, want the hint from the absolute-cwd transcript", *got)
	}
}

// TS-03-02 (V20/RE-06): an absolute cwd OUTSIDE /work ("/home/me") resolves with NO join applied —
// the summary hint must still resolve for a non-/work session.
func TestSummarizerResolvesNonWorkAbsoluteCwd(t *testing.T) {
	s, home := newTestSummarizer(t)
	body := `{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"hint from /home/me"}]}}
`
	writeTranscriptAt(t, home, "/home/me", "sess-1", body)
	got := s.Summarize("claude", "sess-1", "/home/me")
	if got == nil {
		t.Fatal("Summarize fed a non-/work absolute cwd = nil; want the hint (no WorkRoot join)")
	}
	if *got != "hint from /home/me" {
		t.Fatalf("hint = %q, want the hint from the /home/me transcript", *got)
	}
}

// A well-formed transcript yields the last good hint (a later user/assistant turn wins).
func TestSummarizerPresent(t *testing.T) {
	s, home := newTestSummarizer(t)
	body := `{"type":"summary","summary":"older summary"}
{"type":"user","message":{"role":"user","content":"hello there"}}
{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"the latest assistant turn"}]}}
`
	writeTranscriptAt(t, home, testAbsCwd, "sess-1", body)
	got := s.Summarize("claude", "sess-1", testAbsCwd)
	if got == nil {
		t.Fatal("Summarize present transcript = nil, want a hint")
	}
	if *got != "the latest assistant turn" {
		t.Fatalf("hint = %q, want the last good record", *got)
	}
}

// TS-03-06: a partial/truncated FINAL line (as if the hook were appending concurrently) is
// skipped; the parse falls back to the last good record and never errors/panics.
func TestSummarizerTruncatedTrailingLine(t *testing.T) {
	s, home := newTestSummarizer(t)
	// The last line is a half-written record (no closing brace/quote). The good record above
	// it must still be returned.
	body := `{"type":"user","message":{"role":"user","content":"a good earlier turn"}}
{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","tex`
	writeTranscriptAt(t, home, testAbsCwd, "sess-1", body)
	got := s.Summarize("claude", "sess-1", testAbsCwd)
	if got == nil {
		t.Fatal("Summarize with truncated trailing line = nil, want the last good record")
	}
	if *got != "a good earlier turn" {
		t.Fatalf("hint = %q, want the last good record before the truncated line", *got)
	}
}

// A transcript whose ONLY line is truncated yields nil (no good record), never an error/panic.
func TestSummarizerOnlyTruncatedLine(t *testing.T) {
	s, home := newTestSummarizer(t)
	writeTranscriptAt(t, home, testAbsCwd, "sess-1", `{"type":"assistant","message":{"role":"ass`)
	if got := s.Summarize("claude", "sess-1", testAbsCwd); got != nil {
		t.Fatalf("Summarize with only a truncated line = %q, want nil", *got)
	}
}

// encodeCwd is the single cwd-encoding helper; it mirrors Claude's project-dir scheme.
func TestEncodeCwd(t *testing.T) {
	if got := encodeCwd("/work/proj"); got != "-work-proj" {
		t.Fatalf("encodeCwd(/work/proj) = %q, want -work-proj", got)
	}
	if got := encodeCwd("/work/my.app"); got != "-work-my-app" {
		t.Fatalf("encodeCwd(/work/my.app) = %q, want -work-my-app", got)
	}
}

// A summary-type record is used as the hint when no later text turn supersedes it.
func TestSummarizerSummaryRecord(t *testing.T) {
	s, home := newTestSummarizer(t)
	writeTranscriptAt(t, home, testAbsCwd, "sess-1", `{"type":"summary","summary":"Refactor the auth flow"}`+"\n")
	got := s.Summarize("claude", "sess-1", testAbsCwd)
	if got == nil || *got != "Refactor the auth flow" {
		t.Fatalf("Summarize = %v, want the summary record", got)
	}
}

// m-03 (regression): clip caps at summaryMaxLen RUNES, not bytes, so a hint built of multibyte
// runes is truncated on a rune boundary and never carries a broken/replacement char. A summary of
// > summaryMaxLen multibyte runes must clip to exactly summaryMaxLen valid runes.
func TestSummarizerClipRuneSafe(t *testing.T) {
	s, home := newTestSummarizer(t)
	// 250 multibyte runes (each 'é' is 2 bytes) — well over summaryMaxLen and, by bytes, a cut
	// at summaryMaxLen would land mid-rune.
	long := strings.Repeat("é", 250)
	body := `{"type":"assistant","message":{"role":"assistant","content":` +
		mustJSONString(long) + "}}\n"
	writeTranscriptAt(t, home, testAbsCwd, "sess-1", body)
	got := s.Summarize("claude", "sess-1", testAbsCwd)
	if got == nil {
		t.Fatal("Summarize multibyte transcript = nil, want a clipped hint")
	}
	if rc := utf8.RuneCountInString(*got); rc != summaryMaxLen {
		t.Fatalf("clipped hint = %d runes, want %d", rc, summaryMaxLen)
	}
	if !utf8.ValidString(*got) {
		t.Fatalf("clipped hint is not valid UTF-8: %q", *got)
	}
	if strings.ContainsRune(*got, utf8.RuneError) {
		t.Fatalf("clipped hint contains a replacement char: %q", *got)
	}
}

// fullScanHint is a REFERENCE implementation: it walks EVERY line of the file keeping the last good
// hint. TS-06-01 compares the bounded tail read against it to prove the bounded read yields the same
// hint a full scan would (non-tautological — it is a distinct implementation from the code under test).
func fullScanHint(t *testing.T, path string) *string {
	t.Helper()
	f, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	var best *string
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 0, 64*1024), 1<<20)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" {
			continue
		}
		// The reference does its OWN parse (the code under test parses inside scanTranscriptTail),
		// so this stays a distinct implementation rather than a call into the same reader.
		var rec transcriptRecord
		if json.Unmarshal([]byte(line), &rec) != nil {
			continue
		}
		if hint := hintFromRecord(rec); hint != nil {
			best = hint
		}
	}
	return best
}

// TS-06-01 (WK-08): a multi-MB transcript — filler valid records well beyond the tail window plus a
// distinctive last-good record at the end (within the window) — yields the SAME hint the bounded
// tail read produces as a full scan would. Proves the bounded read is correct for the realistic case
// and never walks the whole file.
func TestSummarizerLargeTranscriptMatchesFullScan(t *testing.T) {
	s, home := newTestSummarizer(t)

	var b strings.Builder
	filler := `{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"filler turn"}]}}` + "\n"
	// ~2 MB of filler, far beyond summaryTailBytes (128 KB), so a full scan and a tail read differ in
	// how much they read — but must agree on the final record's hint.
	for b.Len() < 2*1024*1024 {
		b.WriteString(filler)
	}
	const want = "the distinctive final turn"
	b.WriteString(`{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"` + want + `"}]}}` + "\n")
	path := writeTranscriptAt(t, home, testAbsCwd, "sess-1", b.String())

	got := s.Summarize("claude", "sess-1", testAbsCwd)
	if got == nil {
		t.Fatal("Summarize large transcript = nil, want the final record's hint")
	}
	if *got != want {
		t.Fatalf("bounded-read hint = %q, want %q (the last-good record within the tail window)", *got, want)
	}
	// The bounded tail read agrees with a reference full scan of the same file.
	ref := fullScanHint(t, path)
	if ref == nil || *ref != *got {
		t.Fatalf("bounded-read hint %q != full-scan hint %v (the tail read must match a full scan)", *got, ref)
	}
}

// mustJSONString encodes s as a JSON string literal for embedding in a transcript fixture.
func mustJSONString(s string) string {
	b, err := json.Marshal(s)
	if err != nil {
		panic(err)
	}
	return string(b)
}
