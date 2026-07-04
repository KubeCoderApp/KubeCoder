package sessioncli

import (
	"strings"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// TS-08-01 (WK-12/D087): displayCwd strips ONLY the literal "/work/" prefix; /work itself and any
// non-/work cwd render verbatim.
func TestDisplayCwd(t *testing.T) {
	cases := []struct{ in, want string }{
		{"/work/DesignAssistant", "DesignAssistant"},
		{"/work/a/b", "a/b"},
		{"/work", "/work"},         // no trailing slash -> not a /work/ child
		{"/home/me", "/home/me"},   // outside /work -> verbatim
		{"/tmp/x", "/tmp/x"},       // outside /work -> verbatim
		{"/workshop", "/workshop"}, // literal /work/ test: /workshop is NOT a /work child
		{"/work/", "/work/"},       // degenerate: nothing after /work/ -> render absolute, never ""
	}
	for _, c := range cases {
		if got := displayCwd(c.in); got != c.want {
			t.Errorf("displayCwd(%q) = %q, want %q", c.in, got, c.want)
		}
	}
}

// TS-08-03 (WK-12): the no-TTY hint renders the cwd through displayCwd (relative-under-/work).
func TestNoTTYHintDisplaysRelativeCwd(t *testing.T) {
	e := entry{cwd: "/work/DesignAssistant", lastActivityAt: time.Now()}
	hint := noTTYHint(e)
	if !strings.Contains(hint, "DesignAssistant") {
		t.Errorf("hint = %q, want the transformed DesignAssistant", hint)
	}
	if strings.Contains(hint, "/work/DesignAssistant") {
		t.Errorf("hint = %q, must NOT carry the absolute /work/DesignAssistant", hint)
	}
}

// TS-08-04 (WK-12): the display transform NEVER feeds back into matching — the filter still matches
// on the absolute cwd, so a /work/proj session is offered for a /work/proj pwd even though it
// renders as "proj".
func TestDisplayTransformDoesNotAffectFilter(t *testing.T) {
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "claude", State: contracts.SessionStateRunning, Cwd: "/work/proj", LastActivityAt: time.Now()},
	}}
	// The filter matches on the absolute pwd, not the displayed "proj".
	if entries := buildEntries(resp, "/work/proj", nil); len(entries) != 2 || entries[0].label != "claude" {
		t.Errorf("buildEntries(/work/proj) = %+v, want the session offered (filter uses the absolute cwd)", entries)
	}
	// The displayed (relative) form must NOT match as a pwd.
	if entries := buildEntries(resp, "proj", nil); len(entries) != 2 || entries[0].action != actionExit {
		t.Errorf("buildEntries(\"proj\") must NOT match the absolute /work/proj session; got %+v", entries)
	}
}
