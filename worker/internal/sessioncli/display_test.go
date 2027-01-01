package sessioncli

import (
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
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

// TS-08-04 (WK-12): the display transform NEVER feeds back into matching. The routing predicate and
// the Reconnect tab's cwd-aware cursor both compare ABSOLUTE cwds, so a /work/proj session matches a
// /work/proj pwd even though it renders as "proj" — and never matches the rendered form itself.
func TestDisplayTransformDoesNotAffectMatching(t *testing.T) {
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "claude", State: contracts.SessionStateRunning, Cwd: "/work/proj", LastActivityAt: time.Now()},
	}}
	if running := runningInCwd(resp, "/work/proj", nil); len(running) != 1 || running[0].Name != "claude" {
		t.Errorf("runningInCwd(/work/proj) = %v, want the session counted (matching uses the absolute cwd)", running)
	}
	if running := runningInCwd(resp, "proj", nil); len(running) != 0 {
		t.Errorf("runningInCwd(\"proj\") = %v, must NOT match the absolute /work/proj session", running)
	}

	// The row STORES the absolute cwd — the display transform is applied at render time only, so the
	// cursor's cwd compare and a cross-folder open both keep the canonical form.
	rows := buildSessionRows(resp, nil)
	if len(rows) != 1 || rows[0].cwd != "/work/proj" {
		t.Fatalf("rows = %+v, want the absolute cwd stored", rows)
	}
	if cwdRowCursor(rows, "proj") != 0 || cwdRowCursor(rows, "/work/proj") != 0 {
		t.Error("the cwd cursor must compare absolute cwds, never the rendered form")
	}
}
