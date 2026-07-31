package session

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// The transcript-access helpers under test here are shared by both derivations: the bounded tail
// scan behind lastActivityAt (exercised end-to-end in lastactivity_test.go, including the
// truncated-trailing-line and beyond-the-window cases) and the title derivation's whole-file read
// (title_test.go). The retired summarizer's bounded-tail-equals-full-scan property retired with
// it, deliberately: the title derivation replaced the bounded read with a cached whole-file one,
// whose own property tests live in title_test.go (TestTitleWholeFileReadBeyondTailWindow). The
// retired TestSummarizerOnlyTruncatedLine (a file whose only line is truncated yields nothing) is
// rehomed, not retired: TestTitleMissesYieldSessionName's sess-halfline case (title_test.go)
// covers the same file-truncated-to-one-partial-record shape and asserts the same fallback. The
// retired TestSummarizerResolvesNonWorkAbsoluteCwd (a transcript at an absolute cwd OUTSIDE /work
// resolves at that cwd's own D041 dir) is rehomed the same way: TestTitleResolvesNonWorkAbsoluteCwd
// (title_test.go) drives the production titler through that whole path — fixture at the
// independently-derived dir, the same cwd fed back, a transcript-only title required — where the
// non-/work case in TestEncodeCwd below pins the encoding rule alone.

// testAbsCwd is the canonical ABSOLUTE cwd the registry stores (D081) — the same absolute
// path Claude launches from and keys its transcript dir off (D041). The transcript readers are fed
// this value VERBATIM and must encode it with no WorkRoot resolution (V20: no double-join).
const testAbsCwd = "/work/proj"

// writeTranscriptAt writes a .jsonl transcript for sessionId under the INDEPENDENTLY-derived
// D041 transcript dir for absCwd (NOT via transcriptPath), pre-creating the encoded project dir.
// Deriving the path here — not from the code under test — is what makes the path/cwd assertions
// NON-tautological: a test fails if a reader encodes the wrong cwd (e.g. a re-introduced WorkRoot
// join would look under encodeCwd("/work/work/proj") and miss).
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

// encodeCwd is the single cwd-encoding helper; it mirrors Claude's project-dir scheme.
func TestEncodeCwd(t *testing.T) {
	if got := encodeCwd("/work/proj"); got != "-work-proj" {
		t.Fatalf("encodeCwd(/work/proj) = %q, want -work-proj", got)
	}
	if got := encodeCwd("/work/my.app"); got != "-work-my-app" {
		t.Fatalf("encodeCwd(/work/my.app) = %q, want -work-my-app", got)
	}
	// A non-/work absolute cwd: the ENCODING rule alone — both replacements in one path, applied
	// verbatim with no WorkRoot join. The resolution half is TestTitleResolvesNonWorkAbsoluteCwd
	// (title_test.go).
	if got := encodeCwd("/home/ubuntu/.cache"); got != "-home-ubuntu--cache" {
		t.Fatalf("encodeCwd(/home/ubuntu/.cache) = %q, want -home-ubuntu--cache", got)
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
