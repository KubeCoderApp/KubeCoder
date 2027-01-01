package session

import (
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
)

// newTestTitler builds a production titler over a temp home, returning it alongside the home so
// tests place fixtures at the independently-derived D041 path (writeTranscriptAt, transcript_test.go).
func newTestTitler(t *testing.T) (*TranscriptTitler, string) {
	t.Helper()
	home := t.TempDir()
	return NewTranscriptTitler(&config.Config{Home: home}), home
}

// Fixture record builders — each returns one .jsonl line shaped like the record Claude actually
// writes (the per-boot bookkeeping block re-emits the three title-bearing types with a sessionId;
// user turns carry a message with string-or-blocks content).
func recCustomTitle(v string) string {
	return `{"type":"custom-title","customTitle":` + mustJSONString(v) + `,"sessionId":"s"}`
}

func recAiTitle(v string) string {
	return `{"type":"ai-title","aiTitle":` + mustJSONString(v) + `,"sessionId":"s"}`
}

func recLastPrompt(v string) string {
	return `{"type":"last-prompt","lastPrompt":` + mustJSONString(v) + `,"leafUuid":"leaf","sessionId":"s"}`
}

// recLastPromptLeafOnly is the leafUuid-only variant: the writer spreads lastPrompt
// conditionally, so a session with no prompt yet emits a last-prompt record WITHOUT the field.
func recLastPromptLeafOnly() string {
	return `{"type":"last-prompt","leafUuid":"leaf","sessionId":"s"}`
}

// recSummaryField carries a `summary` FIELD (the summaryHint source) — the shape older Claude
// versions wrote as a summary-type record; v2.1.220 never writes one, but the level reads it.
func recSummaryField(v string) string {
	return `{"type":"summary","summary":` + mustJSONString(v) + `,"leafUuid":"leaf"}`
}

func recUserText(v string) string {
	return `{"type":"user","message":{"role":"user","content":` + mustJSONString(v) + `}}`
}

// recUserCommand is a slash-command turn as Claude records it: the command tags in one string
// content, newlines included.
func recUserCommand(name string) string {
	return recUserText("<command-name>" + name + "</command-name>\n<command-message>" +
		strings.TrimPrefix(name, "/") + "</command-message>\n<command-args></command-args>")
}

func recAssistantText(v string) string {
	return `{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":` + mustJSONString(v) + `}]}}`
}

func transcript(lines ...string) string {
	return strings.Join(lines, "\n") + "\n"
}

// titleOf derives the title of a fresh single-transcript fixture under its own temp home.
func titleOf(t *testing.T, name string, lines ...string) string {
	t.Helper()
	titler, home := newTestTitler(t)
	writeTranscriptAt(t, home, testAbsCwd, "sess-t", transcript(lines...))
	return titler.Title(name, "sess-t", testAbsCwd)
}

// Each level of the chain in isolation, and each level shadowing the ones below it.
func TestTitleChainLevels(t *testing.T) {
	allLevels := []string{
		recUserCommand("/clear"),
		recUserText("First question"),
		recSummaryField("Hint"),
		recLastPrompt("Last"),
		recAiTitle("AI"),
		recCustomTitle("Custom"),
	}
	cases := []struct {
		name  string
		lines []string
		want  string
	}{
		{"customTitle alone", []string{recCustomTitle("Custom")}, "Custom"},
		{"aiTitle alone", []string{recAiTitle("AI")}, "AI"},
		{"lastPrompt alone", []string{recLastPrompt("Last")}, "Last"},
		{"summary field alone", []string{recSummaryField("Hint")}, "Hint"},
		{"firstPrompt alone", []string{recUserText("First question")}, "First question"},
		{"commandFallback alone", []string{recUserCommand("/clear")}, "/clear"},
		{"customTitle shadows all", allLevels, "Custom"},
		{"aiTitle shadows lastPrompt and below", allLevels[:5], "AI"},
		{"lastPrompt shadows summaryHint and below", allLevels[:4], "Last"},
		{"summaryHint shadows the sixth level", allLevels[:3], "Hint"},
		{"firstPrompt shadows commandFallback", allLevels[:2], "First question"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := titleOf(t, "claude-1", c.lines...); got != c.want {
				t.Fatalf("title = %q, want %q", got, c.want)
			}
		})
	}
}

// The title fields are LAST-wins: a later ai-title / custom-title / lastPrompt replaces an
// earlier one.
func TestTitleFieldsLastOccurrenceWins(t *testing.T) {
	cases := []struct {
		name  string
		lines []string
		want  string
	}{
		{"ai-title", []string{recAiTitle("older ai"), recAssistantText("turn"), recAiTitle("newer ai")}, "newer ai"},
		{"custom-title", []string{recCustomTitle("older custom"), recCustomTitle("newer custom")}, "newer custom"},
		{"last-prompt", []string{recLastPrompt("older prompt"), recLastPrompt("newer prompt")}, "newer prompt"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := titleOf(t, "claude-1", c.lines...); got != c.want {
				t.Fatalf("title = %q, want the LATER occurrence %q", got, c.want)
			}
		})
	}
}

// commandFallback is FIRST-wins — the opposite rule from the title fields.
func TestTitleCommandFallbackFirstOccurrenceWins(t *testing.T) {
	got := titleOf(t, "claude-1", recUserCommand("/first-command"), recUserCommand("/second-command"))
	if got != "/first-command" {
		t.Fatalf("title = %q, want the FIRST command capture /first-command", got)
	}
}

// An empty string at any level falls through to the next; a transcript empty at EVERY level
// yields the session name — and the name substitution is per call, never cached.
func TestTitleEmptyStringFallsThrough(t *testing.T) {
	if got := titleOf(t, "claude-1", recCustomTitle(""), recAiTitle("AI"), recCustomTitle("")); got != "AI" {
		t.Fatalf("title = %q, want AI (an empty customTitle must not win)", got)
	}

	titler, home := newTestTitler(t)
	writeTranscriptAt(t, home, testAbsCwd, "sess-empty-levels", transcript(
		recCustomTitle(""), recAiTitle(""), recLastPrompt(""), recSummaryField(""), recUserText(""),
	))
	if got := titler.Title("claude-7", "sess-empty-levels", testAbsCwd); got != "claude-7" {
		t.Fatalf("title = %q, want the session name claude-7", got)
	}
	// The second call answers from the cached "" derivation, and STILL substitutes the caller's
	// (renamed) name — the cache holds the chain result, not the name.
	if got := titler.Title("renamed", "sess-empty-levels", testAbsCwd); got != "renamed" {
		t.Fatalf("title after rename = %q, want renamed", got)
	}
}

// The sixth level's two arms, and the firstPrompt lock.
func TestTitleSixthLevelArms(t *testing.T) {
	// A usable first prompt resolves and LOCKS: a later usable prompt never replaces it.
	if got := titleOf(t, "claude-1", recUserText("How do I fix the build?"), recUserText("a later question")); got != "How do I fix the build?" {
		t.Fatalf("title = %q, want the FIRST usable prompt", got)
	}
	// Only slash commands -> the accumulated commandFallback.
	if got := titleOf(t, "claude-1", recUserCommand("/kubecoder:onboard")); got != "/kubecoder:onboard" {
		t.Fatalf("title = %q, want the command fallback", got)
	}
	// A command then a usable prompt: the lock makes firstPrompt the sixth value and the
	// accumulated fallback is unused.
	if got := titleOf(t, "claude-1", recUserCommand("/clear"), recUserText("the real question")); got != "the real question" {
		t.Fatalf("title = %q, want the locked firstPrompt over the command fallback", got)
	}
}

// The normalizer, rule by rule.
func TestTitleNormalizerRules(t *testing.T) {
	cases := []struct {
		name  string
		lines []string
		want  string
	}{
		{"bash-input returns immediately as ! cmd", // also proves it is tested BEFORE the XML-ish skip
			[]string{recUserText("<bash-input>ls -la</bash-input>")}, "! ls -la"},
		{"bash-input capture is trimmed",
			[]string{recUserText("<bash-input>  ls\n</bash-input>")}, "! ls"},
		{"leading XML-ish tag skipped without locking",
			[]string{recUserText("<local-command-stdout>done</local-command-stdout>"), recUserText("the real prompt")}, "the real prompt"},
		{"interruption marker skipped",
			[]string{recUserText("[Request interrupted by user]"), recUserText("after interrupt")}, "after interrupt"},
		{"interruption marker with a suffix skipped",
			[]string{recUserText("[Request interrupted by user for tool use]"), recUserText("after tool interrupt")}, "after tool interrupt"},
		{"isMeta record skipped",
			[]string{`{"type":"user","isMeta":true,"message":{"role":"user","content":"meta text"}}`, recUserText("real prompt")}, "real prompt"},
		{"isCompactSummary record skipped",
			[]string{`{"type":"user","isCompactSummary":true,"message":{"role":"user","content":"compact text"}}`, recUserText("real prompt")}, "real prompt"},
		{"non-user records never resolve a prompt",
			[]string{recAssistantText("assistant text")}, "claude-1"},
		{"tool_result abandons the whole record", // a text block AFTER the tool_result must not contribute
			[]string{`{"type":"user","message":{"role":"user","content":[{"type":"tool_result","content":"tool output"},{"type":"text","text":"text after the tool_result"}]}}`, recUserText("the real prompt")}, "the real prompt"},
		{"newlines collapse to spaces",
			[]string{recUserText("line one\nline two")}, "line one line two"},
		{"text blocks contribute in order, non-text blocks skipped",
			[]string{`{"type":"user","message":{"role":"user","content":[{"type":"image","source":{"type":"base64"}},{"type":"text","text":"from the text block"}]}}`}, "from the text block"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := titleOf(t, "claude-1", c.lines...); got != c.want {
				t.Fatalf("title = %q, want %q", got, c.want)
			}
		})
	}
}

// Truncation is at 200 UTF-16 code units — not runes, not bytes — trimmed, then suffixed with an
// ellipsis; an astral rune straddling the cut is dropped whole (the surrogate-pair rule).
func TestTitleTruncation(t *testing.T) {
	cases := []struct {
		name string
		text string
		want string
	}{
		{"exactly 200 units untouched",
			strings.Repeat("a", 200), strings.Repeat("a", 200)},
		{"over-long cut to 200 units plus ellipsis",
			strings.Repeat("a", 250), strings.Repeat("a", 200) + "…"},
		{"the cut is trimmed before the ellipsis",
			strings.Repeat("a", 198) + "  " + strings.Repeat("b", 4), strings.Repeat("a", 198) + "…"},
		{"an astral rune straddling the bound is dropped whole",
			// 199 BMP units + two astral runes (2 units each): the first would span units
			// 200-201, so the cut keeps 199 units — a runes-or-bytes cut differs here.
			strings.Repeat("a", 199) + "😀😀", strings.Repeat("a", 199) + "…"},
		{"an astral rune wholly inside the bound is kept",
			// 198 + 2 units = exactly 200; the following 'b' overflows. A rune-counting cut
			// (200 runes) would keep that 'b'.
			strings.Repeat("a", 198) + "😀" + strings.Repeat("b", 10), strings.Repeat("a", 198) + "😀…"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := titleOf(t, "claude-1", recUserText(c.text)); got != c.want {
				t.Fatalf("title = %q, want %q", got, c.want)
			}
		})
	}
}

// R5's case: a transcript well past the 128 KB tail window whose ONLY ai-title sits at the head
// with no re-emission near EOF — the whole-file read resolves it where a tail-bounded read
// cannot.
func TestTitleWholeFileReadBeyondTailWindow(t *testing.T) {
	titler, home := newTestTitler(t)
	var b strings.Builder
	b.WriteString(recAiTitle("the early ai title") + "\n")
	filler := recAssistantText(strings.Repeat("x", 160)) + "\n"
	for b.Len() < transcriptTailBytes+64*1024 {
		b.WriteString(filler)
	}
	writeTranscriptAt(t, home, testAbsCwd, "sess-big", b.String())
	if got := titler.Title("claude-1", "sess-big", testAbsCwd); got != "the early ai title" {
		t.Fatalf("title = %q, want the head ai-title (the read must cover the WHOLE file)", got)
	}
}

// The successor to the retired TestSummarizerResolvesNonWorkAbsoluteCwd (TS-03-02 / V20-RE-06): an
// absolute cwd OUTSIDE /work resolves end-to-end. The fixture sits at the independently-derived
// D041 dir for that cwd (writeTranscriptAt, never transcriptPath) and the titler is fed the SAME
// cwd, so a reader that re-rooted it under a work root would look under
// encodeCwd("/work/home/ubuntu/.cache"), find nothing, and fall back to the session name — and the
// expected string is one only the transcript can supply.
func TestTitleResolvesNonWorkAbsoluteCwd(t *testing.T) {
	const nonWorkCwd = "/home/ubuntu/.cache"
	titler, home := newTestTitler(t)
	writeTranscriptAt(t, home, nonWorkCwd, "sess-nonwork", transcript(recAiTitle("title from outside /work")))
	if got := titler.Title("claude-1", "sess-nonwork", nonWorkCwd); got != "title from outside /work" {
		t.Fatalf("non-/work cwd title = %q, want the transcript's ai-title (a WorkRoot join misses and yields claude-1)", got)
	}
}

// The sidechain verdict is FIRST-record-only: the first record in file order decides — true or
// false, an absent key reading false — and nothing after it can change the verdict.
func TestTitleSidechainFirstRecordDecides(t *testing.T) {
	// First record isSidechain:true -> the session name, whatever the rest of the file says.
	got := titleOf(t, "claude-1",
		`{"type":"user","isSidechain":true,"message":{"role":"user","content":"subagent prompt"}}`,
		recAiTitle("AI"), recCustomTitle("Custom"))
	if got != "claude-1" {
		t.Fatalf("sidechain transcript title = %q, want the session name claude-1", got)
	}
	// First record isSidechain:false followed by interleaved true records -> resolves normally.
	// An any-record implementation fails here and only here.
	got = titleOf(t, "claude-1",
		`{"type":"user","isSidechain":false,"message":{"role":"user","content":"main prompt"}}`,
		`{"type":"user","isSidechain":true,"message":{"role":"user","content":"interleaved subagent turn"}}`,
		recAiTitle("AI"))
	if got != "AI" {
		t.Fatalf("interleaved transcript title = %q, want AI (only the FIRST record decides)", got)
	}
	// A first record with NO isSidechain key at all still decides: absent reads false, locked.
	got = titleOf(t, "claude-1",
		recUserText("main prompt with no key"),
		`{"type":"user","isSidechain":true,"message":{"role":"user","content":"later subagent turn"}}`,
		recAiTitle("AI"))
	if got != "AI" {
		t.Fatalf("keyless-first transcript title = %q, want AI (absent reads false, locked)", got)
	}
}

// An unchanged transcript is served from memory; a grown one — the only change the append-only
// transcript makes — re-derives. An in-place rewrite preserving (mtime, size) stays a cache hit:
// the key is exact for the append-only file, not for arbitrary edits.
func TestTitleCacheOnMtimeAndSize(t *testing.T) {
	titler, home := newTestTitler(t)
	path := writeTranscriptAt(t, home, testAbsCwd, "sess-c", transcript(recAiTitle("cache-A")))
	if got := titler.Title("claude-1", "sess-c", testAbsCwd); got != "cache-A" {
		t.Fatalf("first derivation = %q, want cache-A", got)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	// Rewrite with a DIFFERENT same-length title and restore the mtime: (mtime, size) unchanged,
	// so a cache hit — the old value coming back proves the file was not re-read.
	if err := os.WriteFile(path, []byte(transcript(recAiTitle("cache-B"))), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(path, info.ModTime(), info.ModTime()); err != nil {
		t.Fatal(err)
	}
	if got := titler.Title("claude-1", "sess-c", testAbsCwd); got != "cache-A" {
		t.Fatalf("unchanged-key derivation = %q, want the cached cache-A (no re-read)", got)
	}
	// A real change (the append-only file grew) must re-derive.
	if err := os.WriteFile(path, []byte(transcript(recAiTitle("cache-C-after-change"))), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := titler.Title("claude-1", "sess-c", testAbsCwd); got != "cache-C-after-change" {
		t.Fatalf("changed-transcript derivation = %q, want cache-C-after-change (never stale)", got)
	}
}

// Concurrent derivations of the same and of different transcripts are race-free (-race gates
// the module) and each returns its own transcript's title.
func TestTitleCacheConcurrentDerivations(t *testing.T) {
	titler, home := newTestTitler(t)
	writeTranscriptAt(t, home, testAbsCwd, "sess-x", transcript(recAiTitle("title-x")))
	writeTranscriptAt(t, home, testAbsCwd, "sess-y", transcript(recAiTitle("title-y")))
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		sess, want := "sess-x", "title-x"
		if i%2 == 1 {
			sess, want = "sess-y", "title-y"
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 25; j++ {
				if got := titler.Title("claude-1", sess, testAbsCwd); got != want {
					t.Errorf("concurrent Title(%s) = %q, want %q", sess, got, want)
					return
				}
			}
		}()
	}
	wg.Wait()
}

// R4: every miss yields the session name — never an error, never a panic.
func TestTitleMissesYieldSessionName(t *testing.T) {
	titler, home := newTestTitler(t)
	if got := titler.Title("claude-1", "", testAbsCwd); got != "claude-1" {
		t.Fatalf("empty sessionId title = %q, want claude-1", got)
	}
	if got := titler.Title("claude-2", "sess-none", testAbsCwd); got != "claude-2" {
		t.Fatalf("missing-transcript title = %q, want claude-2", got)
	}
	writeTranscriptAt(t, home, testAbsCwd, "sess-zero", "")
	if got := titler.Title("claude-3", "sess-zero", testAbsCwd); got != "claude-3" {
		t.Fatalf("zero-length transcript title = %q, want claude-3", got)
	}
	// An unreadable transcript: a directory at the path — the open succeeds, the read fails.
	if err := os.MkdirAll(filepath.Join(home, ".claude", "projects", encodeCwd(testAbsCwd), "sess-dir.jsonl"), 0o755); err != nil {
		t.Fatal(err)
	}
	if got := titler.Title("claude-4", "sess-dir", testAbsCwd); got != "claude-4" {
		t.Fatalf("unreadable transcript title = %q, want claude-4", got)
	}
	writeTranscriptAt(t, home, testAbsCwd, "sess-halfline", `{"type":"ai-title","aiTi`)
	if got := titler.Title("claude-5", "sess-halfline", testAbsCwd); got != "claude-5" {
		t.Fatalf("only-truncated-line title = %q, want claude-5", got)
	}
	// content neither a string nor an array of blocks.
	writeTranscriptAt(t, home, testAbsCwd, "sess-badcontent", transcript(
		`{"type":"user","message":{"role":"user","content":42}}`,
		`{"type":"user","message":{"role":"user","content":{"weird":true}}}`,
	))
	if got := titler.Title("claude-6", "sess-badcontent", testAbsCwd); got != "claude-6" {
		t.Fatalf("bad-content title = %q, want claude-6", got)
	}
}

// A partial trailing line (Claude appending while the worker reads) is skipped; the records
// before it still resolve.
func TestTitlePartialTrailingLineTolerated(t *testing.T) {
	titler, home := newTestTitler(t)
	body := recAiTitle("good title") + "\n" + `{"type":"user","message":{"role":"user","content":"half-writ`
	writeTranscriptAt(t, home, testAbsCwd, "sess-append", body)
	if got := titler.Title("claude-1", "sess-append", testAbsCwd); got != "good title" {
		t.Fatalf("title = %q, want good title (the half-written line is skipped)", got)
	}
}

// The four observed sessions, as fixture-shaped record patterns: the strings the operator's own
// /resume showed for them.
func TestTitleObservedSessionShapes(t *testing.T) {
	const imgPrompt = `The image is at "imagePullPolicy: IfNotPresent"` + "…"
	cases := []struct {
		name  string
		lines []string
		want  string
	}{
		{"a9a4b324 lastPrompt", []string{
			recUserText("Can you check the image pull policy?"),
			recAssistantText("Looking at the manifest now."),
			recLastPrompt(imgPrompt),
		}, imgPrompt},
		{"525828ae command", []string{
			recUserCommand("/kubecoder:onboard"),
			recLastPromptLeafOnly(),
		}, "/kubecoder:onboard"},
		{"875d4d46 clear", []string{
			recUserCommand("/clear"),
			recUserText("<local-command-stdout></local-command-stdout>"),
			recLastPromptLeafOnly(),
		}, "/clear"},
		{"6df351a4 plugin", []string{
			recUserCommand("/plugin"),
			recLastPromptLeafOnly(),
		}, "/plugin"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := titleOf(t, "claude-1", c.lines...); got != c.want {
				t.Fatalf("title = %q, want %q", got, c.want)
			}
		})
	}
}

// Derive is the registry fold's read: the chain's OWN result — never the name substitution Title
// applies — together with the stat it was taken at, and whether the transcript could be stat'd at
// all. The three misses that Title papers over with the name are distinguishable here: a
// transcript that is not there derives nothing, while one that resolves no label derives a real,
// dated, empty-titled derivation the fold stores as an absent title.
func TestDeriveReportsTheChainsOwnResultAndTheStat(t *testing.T) {
	titler, home := newTestTitler(t)
	path := writeTranscriptAt(t, home, testAbsCwd, "sess-d", transcript(recAiTitle("the derived label")))
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}

	d, ok := titler.Derive("sess-d", testAbsCwd)
	if !ok {
		t.Fatal("Derive reported no transcript for a fixture that exists")
	}
	if d.Title != "the derived label" {
		t.Errorf("Derive title = %q, want the chain's result", d.Title)
	}
	if d.Size != info.Size() || !d.Mtime.Equal(info.ModTime()) {
		t.Errorf("Derive stat = (%v, %d), want the transcript's (%v, %d)", d.Mtime, d.Size, info.ModTime(), info.Size())
	}

	// A transcript resolving NO label still derives — dated, empty-titled — which is what makes the
	// fold's stored stat exact beside an absent title.
	empty := writeTranscriptAt(t, home, testAbsCwd, "sess-none", transcript(recLastPromptLeafOnly()))
	emptyInfo, err := os.Stat(empty)
	if err != nil {
		t.Fatal(err)
	}
	d, ok = titler.Derive("sess-none", testAbsCwd)
	if !ok || d.Title != "" || d.Size != emptyInfo.Size() {
		t.Errorf("label-less Derive = (%+v, %v), want a dated derivation carrying no title", d, ok)
	}
	if got := titler.Title("claude-9", "sess-none", testAbsCwd); got != "claude-9" {
		t.Errorf("Title over the same transcript = %q, want the name — the substitution is Title's alone", got)
	}

	// No transcript at all: nothing to date, so nothing to store.
	if d, ok := titler.Derive("sess-absent", testAbsCwd); ok {
		t.Errorf("Derive over an absent transcript = %+v, want no derivation", d)
	}
	if d, ok := titler.Derive("", testAbsCwd); ok {
		t.Errorf("Derive with no sessionId = %+v, want no derivation", d)
	}
}

// The whole-file parse survives the process that paid for it: a titler seeded with the derivation a
// registry row stored answers from memory, exactly as if it had derived the file itself. Proven the
// way TestTitleCacheOnMtimeAndSize proves a cache hit — the file's CONTENT is changed under a
// preserved (mtime, size), so the seeded answer is one only the memo can give.
func TestSeedInstallsAStoredDerivation(t *testing.T) {
	titler, home := newTestTitler(t)
	path := writeTranscriptAt(t, home, testAbsCwd, "sess-s", transcript(recAiTitle("stored-A1")))
	stored, ok := titler.Derive("sess-s", testAbsCwd)
	if !ok {
		t.Fatal("Derive reported no transcript for a fixture that exists")
	}
	if err := os.WriteFile(path, []byte(transcript(recAiTitle("ondisk-B1"))), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(path, stored.Mtime, stored.Mtime); err != nil {
		t.Fatal(err)
	}

	// The next pod: a cold titler over the same home, holding only what the row stored.
	next := NewTranscriptTitler(&config.Config{Home: home})
	if got := next.Title("claude-1", "sess-s", testAbsCwd); got != "ondisk-B1" {
		t.Fatalf("cold titler = %q, want the file's own title — the fixture must be re-derivable", got)
	}
	next = NewTranscriptTitler(&config.Config{Home: home})
	next.Seed("sess-s", testAbsCwd, stored)
	if got := next.Title("claude-1", "sess-s", testAbsCwd); got != "stored-A1" {
		t.Fatalf("seeded titler = %q, want the stored stored-A1 (the seed must spare the parse)", got)
	}

	// A seed whose transcript has since grown is stale and is re-derived rather than served.
	if err := os.WriteFile(path, []byte(transcript(recAiTitle("grown-C-after-the-seed"))), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := next.Title("claude-1", "sess-s", testAbsCwd); got != "grown-C-after-the-seed" {
		t.Errorf("seeded titler over a grown transcript = %q, want the re-derived title", got)
	}
	// An empty sessionId resolves no transcript path, so it seeds nothing rather than poisoning one.
	next.Seed("", testAbsCwd, stored)
	if len(next.cache) != 1 {
		t.Errorf("memo entries = %d, want 1 — an id-less seed must install nothing", len(next.cache))
	}
}
