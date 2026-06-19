package session

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
)

// testWorkRoot is the absolute work root the test summarizer resolves the relative registry cwd
// against — matching the worker's /work mount (config.DefaultWorkRoot). Combined with the
// relative cwd "proj" this yields the absolute launch cwd "/work/proj" Claude keys its transcript
// dir off (D041).
const testWorkRoot = "/work"

// testRelCwd / testAbsCwd are the relative cwd the REGISTRY stores and the absolute cwd Claude
// LAUNCHES from. The summarizer is fed the relative one; it must resolve to the absolute one
// before encoding the transcript dir.
const (
	testRelCwd = "proj"
	testAbsCwd = testWorkRoot + "/" + testRelCwd // /work/proj
)

// writeTranscriptAt writes a .jsonl transcript for sessionId under the INDEPENDENTLY-derived
// D041 transcript dir for absCwd (NOT via the summarizer's own transcriptPath), pre-creating the
// encoded project dir. Deriving the path here — not from the code under test — is what makes the
// path/cwd assertions NON-tautological: the test fails if the summarizer encodes the wrong cwd.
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

// newTestSummarizer builds a production summarizer over a temp home and the test work root, and
// returns it alongside the home so tests can place fixtures at the independently-derived path.
func newTestSummarizer(t *testing.T) (*transcriptSummarizer, string) {
	t.Helper()
	home := t.TempDir()
	return newTranscriptSummarizer(&config.Config{Home: home, WorkRoot: testWorkRoot}), home
}

// TS-03-05: no transcript file -> nil, no error, no panic.
func TestSummarizerNoTranscript(t *testing.T) {
	s, _ := newTestSummarizer(t)
	if got := s.Summarize("claude", "sess-1", testRelCwd); got != nil {
		t.Fatalf("Summarize with no transcript = %q, want nil", *got)
	}
}

// Empty sessionId is a miss (no transcript locatable).
func TestSummarizerEmptySessionId(t *testing.T) {
	s, _ := newTestSummarizer(t)
	if got := s.Summarize("claude", "", testRelCwd); got != nil {
		t.Fatalf("Summarize with empty sessionId = %q, want nil", *got)
	}
}

// M-01 (regression): given the RELATIVE cwd the registry stores ("proj"), the summarizer must
// locate the transcript at the ABSOLUTE D041 path (~/.claude/projects/-work-proj/<id>.jsonl) that
// Claude actually writes — keyed off the absolute LAUNCH cwd. The fixture is written at the
// independently-derived absolute path; if the summarizer encoded the relative cwd ("proj" ->
// ~/.claude/projects/proj/...) it would open the wrong (non-existent) dir and return nil, failing
// this test. This is the non-tautological guard the prior path tests lacked.
func TestSummarizerResolvesRelativeCwdToAbsoluteTranscriptDir(t *testing.T) {
	s, home := newTestSummarizer(t)
	body := `{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"resolved via the absolute launch cwd"}]}}
`
	// Fixture lives at the ABSOLUTE-cwd transcript dir (what Claude writes); the summarizer is
	// fed the RELATIVE cwd and must resolve to it.
	writeTranscriptAt(t, home, testAbsCwd, "sess-1", body)
	got := s.Summarize("claude", "sess-1", testRelCwd)
	if got == nil {
		t.Fatal("Summarize fed the relative cwd = nil; want the hint at the absolute D041 transcript dir")
	}
	if *got != "resolved via the absolute launch cwd" {
		t.Fatalf("hint = %q, want the hint from the absolute-cwd transcript", *got)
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
	got := s.Summarize("claude", "sess-1", testRelCwd)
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
	got := s.Summarize("claude", "sess-1", testRelCwd)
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
	if got := s.Summarize("claude", "sess-1", testRelCwd); got != nil {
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
	got := s.Summarize("claude", "sess-1", testRelCwd)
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
	got := s.Summarize("claude", "sess-1", testRelCwd)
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

// mustJSONString encodes s as a JSON string literal for embedding in a transcript fixture.
func mustJSONString(s string) string {
	b, err := json.Marshal(s)
	if err != nil {
		panic(err)
	}
	return string(b)
}
