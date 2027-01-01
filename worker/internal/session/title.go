package session

import (
	"bufio"
	"bytes"
	"encoding/json"
	"os"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
)

// TitleDeriver derives a tracked session's display title from its transcript. It is an
// injectable seam (the lastActivityDeriver idiom) — exported, unlike its sibling, so
// view builders outside this package (the headless engine) can hold it too — letting tests replace
// it with a fake that never reads a real transcript and letting callers prove the read happens off
// their locks.
type TitleDeriver interface {
	// Title returns the session's display title: the transcript-derived title when one resolves,
	// else the session's registry name — so the result is always non-empty for a non-empty name
	// and no downstream surface repeats the substitution. It never errors and never panics:
	// every miss (empty sessionId, no transcript, an unreadable file, a transcript resolving no
	// display string) yields the name.
	Title(name, sessionId, cwd string) string
}

// managerTitler is what the INTERACTIVE manager needs from the title derivation: the shared
// TitleDeriver every view path calls, plus the two the registry fold uses — Derive, the chain's own
// result together with the transcript stat it was taken at, and Seed, the reverse, installing a
// derivation taken by an earlier process into the memo. The wider shape is the manager's alone: the
// headless engine holds TitleDeriver and stores no derivation, so the shared seam stays two methods
// narrower than the manager's field.
type managerTitler interface {
	TitleDeriver
	Derive(sessionId, cwd string) (TitleDerivation, bool)
	Seed(sessionId, cwd string, d TitleDerivation)
}

var (
	_ TitleDeriver  = (*TranscriptTitler)(nil)
	_ managerTitler = (*TranscriptTitler)(nil)
)

// TranscriptTitler is the production TitleDeriver: it locates Claude's transcript through
// transcriptPath (the single D041 resolution site, transcript.go) and copies Claude Code v2.1.220's
// OWN resume-list title algorithm — the record fold (qUr/$0h/P0h), the prompt normalizer (oxt)
// and the precedence chain (P4l), extracted verbatim in
// KubeCoderSpecs/slices/126_session_title_identification/claude_resume_algorithm.md; the
// comments below cite those function names. Unlike the tail-bounded readers it reads the WHOLE
// file: the value a level needs (an ai-title emitted once, early in a long uninterrupted
// session) can sit anywhere in it. Each derivation is memoized in memory on the transcript's
// (mtime, size) pair so repeated list calls stay cheap — one entry per tracked session's
// transcript, no eviction, safe under concurrent derivation.
type TranscriptTitler struct {
	home string

	mu    sync.Mutex
	cache map[string]TitleDerivation
}

// TitleDerivation is one derivation of a session's title together with the transcript stat it was
// taken at. It is a single shape serving three roles — the memo's entry, Derive's return, and the
// triple the registry row stores — which is what lets a stored row seed the memo exactly.
//
// Title is the CHAIN's result — possibly "" (no display string) — never the substituted session
// name: a rename must change the fallback without invalidating the derivation, so the name
// substitution happens per call, after the lookup. The stat pair therefore dates the DERIVATION,
// not the title: a derivation that resolved no label is still a derivation, and re-running it at
// the same (mtime, size) resolves no label again.
type TitleDerivation struct {
	Mtime time.Time
	Size  int64
	Title string
}

// NewTranscriptTitler builds the production titler rooted at the config's Home.
func NewTranscriptTitler(cfg *config.Config) *TranscriptTitler {
	return &TranscriptTitler{home: cfg.Home, cache: map[string]TitleDerivation{}}
}

// Title returns the transcript-derived display title, else name.
func (t *TranscriptTitler) Title(name, sessionId, cwd string) string {
	if d, ok := t.Derive(sessionId, cwd); ok && d.Title != "" {
		return d.Title
	}
	return name
}

// Seed installs a derivation taken by an EARLIER PROCESS — the triple a registry row stores — into
// the memo, under the same (mtime, size) key a live derivation keys it on. It reads nothing: a
// seeded entry whose transcript has since grown mismatches on the next stat and is re-derived, so a
// stale seed costs the parse it was meant to save and never serves a wrong title. An empty
// sessionId resolves no transcript path and seeds nothing.
func (t *TranscriptTitler) Seed(sessionId, cwd string, d TitleDerivation) {
	if sessionId == "" {
		return
	}
	path := transcriptPath(t.home, sessionId, cwd)
	t.mu.Lock()
	t.cache[path] = d
	t.mu.Unlock()
}

// Derive returns the chain's result for the session's transcript together with the stat it was
// taken at, and whether the transcript could be stat'd at all — false for an empty sessionId or a
// file that is not there. The Title is "" when no display string resolves (an unreadable file, a
// sidechain transcript, every level empty), which is a derivation like any other and is memoized
// and reported as one.
//
// Cache protocol: the (mtime, size) key is captured BEFORE the read, so a write landing mid-read
// can only store content NEWER than its key — the next call re-stats, mismatches, and re-reads.
// mtime alone has second-or-worse granularity on some filesystems; pairing it with the size makes
// the check exact for the append-only transcript, which only ever grows: a grown transcript is
// therefore never served stale, and an unchanged one is answered from memory without touching the
// file beyond the stat. The pair is NOT exact for arbitrary edits — an in-place rewrite preserving
// both size and mtime hits the cache and serves the old title, which TestTitleCacheOnMtimeAndSize
// pins deliberately. The file read itself runs outside t.mu so derivations of different
// transcripts never serialize; concurrent derivations of the same transcript may both read, and
// either result is valid at its key.
func (t *TranscriptTitler) Derive(sessionId, cwd string) (TitleDerivation, bool) {
	if sessionId == "" {
		return TitleDerivation{}, false
	}
	path := transcriptPath(t.home, sessionId, cwd)
	info, err := os.Stat(path)
	if err != nil {
		return TitleDerivation{}, false
	}
	t.mu.Lock()
	e, ok := t.cache[path]
	t.mu.Unlock()
	if ok && e.Size == info.Size() && e.Mtime.Equal(info.ModTime()) {
		return e, true
	}
	d := TitleDerivation{Mtime: info.ModTime(), Size: info.Size(), Title: deriveTranscriptTitle(path)}
	t.mu.Lock()
	t.cache[path] = d
	t.mu.Unlock()
	return d, true
}

// deriveTranscriptTitle folds every record of the transcript in file order and resolves the
// precedence chain. It reads the whole file line by line, keeping only the fold state in memory.
// An unparseable line is skipped: Claude (or the SessionStart hook) may be appending while the
// worker reads, so a partial trailing line is normal — and any open or read failure simply
// resolves no title, per the transcript readers' shared never-error contract.
func deriveTranscriptTitle(path string) string {
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()

	var st titleState
	reader := bufio.NewReader(f)
	for {
		raw, err := reader.ReadString('\n')
		if line := strings.TrimSpace(raw); line != "" {
			var rec titleRecord
			if json.Unmarshal([]byte(line), &rec) == nil {
				st.fold(rec)
			}
		}
		if err != nil {
			break
		}
	}
	return st.title()
}

// titleRecord is the title derivation's tolerant projection of one transcript record. Every
// field is a json.RawMessage because the source type-checks each field INDIVIDUALLY
// (`typeof d === "string"`, `=== true`): a record carrying one wrong-typed field still
// contributes its others, which a typed-struct parse — rejecting the whole line — would lose.
type titleRecord struct {
	Type             json.RawMessage `json:"type"`
	IsSidechain      json.RawMessage `json:"isSidechain"`
	IsMeta           json.RawMessage `json:"isMeta"`
	IsCompactSummary json.RawMessage `json:"isCompactSummary"`
	CustomTitle      json.RawMessage `json:"customTitle"`
	AiTitle          json.RawMessage `json:"aiTitle"`
	LastPrompt       json.RawMessage `json:"lastPrompt"`
	Summary          json.RawMessage `json:"summary"`
	Message          json.RawMessage `json:"message"`
}

// titleState is the fold state the source's qUr accumulates over the records, reduced to what
// the title chain reads. The four field-map strings need no set-tracking: the chain treats ""
// and absent identically (JS-falsy ||), so last-wins assignment of the raw string is exact.
type titleState struct {
	// sidechainSet locks the sidechain verdict to the FIRST record in file order — true OR
	// false, an absent key reading false — and no later record can change it.
	sidechainSet bool
	sidechain    bool

	firstPrompt string
	// firstPromptLocked is in-memory fold state, never a transcript field: once one record's
	// normalized prompt resolves, no later record is considered for the sixth level.
	firstPromptLocked bool
	// commandFallback is FIRST-wins across the scan — the opposite of the last-wins fields.
	commandFallback string

	customTitle string
	aiTitle     string
	lastPrompt  string
	summaryHint string // the record FIELD is named `summary`; the fold is where the rename happens
}

// fold accumulates one record (the source's qUr calling $0h and applying the P0h field map).
// The field map reads off EVERY record regardless of its type, last occurrence winning.
func (st *titleState) fold(rec titleRecord) {
	if !st.sidechainSet {
		st.sidechainSet = true
		st.sidechain = jsonTrue(rec.IsSidechain)
	}
	// $0h: skipped entirely once locked; a <command-name> capture feeds the first-wins fallback
	// even when the record resolves no display string.
	if !st.firstPromptLocked {
		if prompt, ok := normalizePrompt(rec, &st.commandFallback); ok {
			st.firstPrompt = prompt
			st.firstPromptLocked = true
		}
	}
	if v, ok := jsonString(rec.CustomTitle); ok {
		st.customTitle = v
	}
	if v, ok := jsonString(rec.AiTitle); ok {
		st.aiTitle = v
	}
	if v, ok := jsonString(rec.LastPrompt); ok {
		st.lastPrompt = v
	}
	if v, ok := jsonString(rec.Summary); ok {
		st.summaryHint = v
	}
}

// title resolves the chain (the source's P4l): a sidechain transcript resolves nothing; else
// customTitle → aiTitle → lastPrompt → summaryHint → (firstPrompt when locked, else
// commandFallback), where an empty string at any level falls through to the next — the source
// coalesces with JS-falsy || over a helper that passes the empty string through.
func (st *titleState) title() string {
	if st.sidechain {
		return ""
	}
	sixth := st.commandFallback
	if st.firstPromptLocked {
		sixth = st.firstPrompt
	}
	result := st.customTitle
	if result == "" {
		result = st.aiTitle
	}
	if result == "" {
		result = st.lastPrompt
	}
	if result == "" {
		result = st.summaryHint
	}
	if result == "" {
		result = sixth
	}
	return result
}

// The three regexes the normalizer applies, verbatim from the source (D0h, the bash-input
// pattern, xLi). Go's RE2 accepts all three as written, but its character classes are not JS's:
// \s is ASCII where JS's is Unicode-wide, and . matches CR and the Unicode line separators
// where JS's (no s flag) does not.
var (
	commandNameRe = regexp.MustCompile(`<command-name>(.*?)</command-name>`)
	bashInputRe   = regexp.MustCompile(`<bash-input>([\s\S]*?)</bash-input>`)
	promptSkipRe  = regexp.MustCompile(`^(?:\s*<[a-z][\w-]*[\s>]|\[Request interrupted by user[^\]]*\])`)
)

// titleMaxUTF16 is the normalizer's truncation bound: 200 UTF-16 code units — the unit JS
// strings measure length in, NOT runes and NOT bytes (an astral rune costs 2 units).
const titleMaxUTF16 = 200

// normalizePrompt is the source's prompt normalizer (oxt): it returns the display string for ONE
// record and whether one resolved, accumulating a <command-name> capture into the caller's
// first-wins commandFallback. Only user records count, meta and compact-summary ones are
// skipped, and per candidate, in order: newlines collapse to spaces and the result is trimmed
// (empty → skip); a <command-name> match feeds the fallback and the candidate is skipped, never
// returned; a <bash-input> match returns "! <cmd>" immediately; the skip regex drops XML-ish
// openers and interruption markers; an over-long candidate is cut at titleMaxUTF16, trimmed, and
// suffixed with an ellipsis.
func normalizePrompt(rec titleRecord, commandFallback *string) (string, bool) {
	if s, _ := jsonString(rec.Type); s != "user" {
		return "", false
	}
	if jsonTrue(rec.IsMeta) || jsonTrue(rec.IsCompactSummary) {
		return "", false
	}
	candidates, ok := promptCandidates(rec.Message)
	if !ok {
		return "", false
	}
	return normalizeCandidates(candidates, commandFallback)
}

// normalizeCandidates is normalizePrompt's per-candidate pass over one record's candidates.
func normalizeCandidates(candidates []string, commandFallback *string) (string, bool) {
	for _, cand := range candidates {
		s := strings.TrimSpace(strings.ReplaceAll(cand, "\n", " "))
		if s == "" {
			continue
		}
		if m := commandNameRe.FindStringSubmatch(s); m != nil {
			if *commandFallback == "" {
				*commandFallback = m[1]
			}
			continue
		}
		if m := bashInputRe.FindStringSubmatch(s); m != nil {
			return "! " + strings.TrimSpace(m[1]), true
		}
		if promptSkipRe.MatchString(s) {
			continue
		}
		if cut, truncated := cutUTF16(s, titleMaxUTF16); truncated {
			return strings.TrimSpace(cut) + "…", true
		}
		return s, true
	}
	return "", false
}

// promptCandidates extracts the candidate strings from a record's message content, reporting
// ok=false when the record must be abandoned: no message, an un-message-shaped value, or a
// tool_result block ANYWHERE in the array — the source returns from the whole record on one, so
// even a text block collected before it never becomes a candidate. A block that is not an
// object, or a typed block other than text-with-a-string, is skipped without abandoning the
// record; a content value that is neither a string nor an array yields no candidates.
func promptCandidates(message json.RawMessage) ([]string, bool) {
	if len(message) == 0 {
		return nil, false
	}
	var msg struct {
		Content json.RawMessage `json:"content"`
	}
	if err := json.Unmarshal(message, &msg); err != nil {
		return nil, false
	}
	return contentCandidates(msg.Content)
}

// contentCandidates extracts the candidate strings from a content value, a string or an array of
// blocks, on promptCandidates' terms.
func contentCandidates(content json.RawMessage) ([]string, bool) {
	if s, ok := jsonString(content); ok {
		return []string{s}, true
	}
	var blocks []json.RawMessage
	if err := json.Unmarshal(content, &blocks); err != nil {
		return nil, true
	}
	var candidates []string
	for _, b := range blocks {
		var blk struct {
			Type json.RawMessage `json:"type"`
			Text json.RawMessage `json:"text"`
		}
		if json.Unmarshal(b, &blk) != nil {
			continue
		}
		bt, _ := jsonString(blk.Type)
		if bt == "tool_result" {
			return nil, false
		}
		if bt == "text" {
			if txt, ok := jsonString(blk.Text); ok {
				candidates = append(candidates, txt)
			}
		}
	}
	return candidates, true
}

// cutUTF16 returns s cut to at most max UTF-16 code units and whether it cut anything. The unit
// accounting mirrors JS: a BMP rune is 1 unit, an astral rune 2 — and a rune that would straddle
// the bound is dropped whole, which is exactly the source's drop of a trailing high surrogate (a
// surrogate pair is never split). Go strings hold whole runes — a lone surrogate in the JSON
// decodes to U+FFFD, a BMP rune — so the straddle case is precisely an astral rune at the bound.
func cutUTF16(s string, max int) (string, bool) {
	units := 0
	for i, r := range s {
		w := 1
		if r > 0xFFFF {
			w = 2
		}
		if units+w > max {
			return s[:i], true
		}
		units += w
	}
	return s, false
}

// jsonString unmarshals a raw field as a JSON string, reporting false for an absent field or any
// other JSON type — the Go rendering of the source's per-field `typeof d === "string"` checks.
// The syntactic check matters: json.Unmarshal maps JSON null onto the zero string WITHOUT error,
// and a null field must not read as a set-but-empty "" (it would wrongly overwrite a last-wins
// field).
func jsonString(raw json.RawMessage) (string, bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '"' {
		return "", false
	}
	var s string
	if err := json.Unmarshal(trimmed, &s); err != nil {
		return "", false
	}
	return s, true
}

// jsonTrue reports whether a raw field is the JSON literal true — the source's `=== true`
// checks: any other value, of any type, and an absent field all read false.
func jsonTrue(raw json.RawMessage) bool {
	var b bool
	return json.Unmarshal(raw, &b) == nil && b
}
