package sessioncli

import (
	"bytes"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// listNow is the fixed reference instant every list test humanizes against, so the relative
// last-activity column is deterministic (no real clock).
var listNow = time.Date(2026, 7, 17, 12, 0, 0, 0, time.UTC)

// listDepsFor builds test ListDeps over the shared fakeClient (cli_test.go) with buffer writers and
// a frozen clock — no network, no terminal.
func listDepsFor(f *fakeClient) (ListDeps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	return ListDeps{
		Client: f,
		Out:    &out,
		Err:    &errb,
		Now:    func() time.Time { return listNow },
	}, &out, &errb
}

// bothKinds is the canonical cross-kind list: one interactive session (a transcript-derived title)
// and one headless session (its title is its name — the daemon's fallback for a session whose
// transcript yields nothing), in the daemon's most-recently-active-first order.
func bothKinds() contracts.SessionListResponse {
	return contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{
			Name:           "claude-1",
			Mode:           contracts.SessionModeInteractive,
			State:          contracts.SessionStateRunning,
			Cwd:            "/work/KubeCoder",
			LastActivityAt: listNow.Add(-5 * time.Minute),
			Title:          "Fix the flaky picker test",
		},
		{
			Name:           "claude-headless-2",
			Mode:           contracts.SessionModeHeadless,
			State:          contracts.SessionStateStopped,
			Cwd:            "/work/HelmCharts",
			LastActivityAt: listNow.Add(-2 * time.Hour),
			Title:          "claude-headless-2",
		},
	}}
}

// CT-11 (human): the list is CROSS-KIND — both sessions render, and the `mode` column tells them
// apart. This is the exact omission A2 exists to prevent: the connect verbs filter headless out,
// `list` must not.
func TestListHumanIsCrossKindWithModeColumn(t *testing.T) {
	d, out, errb := listDepsFor(&fakeClient{listResp: bothKinds()})

	if code := List(d, false); code != 0 {
		t.Fatalf("List exit = %d, want 0", code)
	}
	if errb.Len() != 0 {
		t.Errorf("stderr = %q, want empty on the success path", errb.String())
	}

	got := out.String()
	for _, want := range []string{"claude-1", "claude-headless-2", "interactive", "headless"} {
		if !strings.Contains(got, want) {
			t.Errorf("human render missing %q; got:\n%s", want, got)
		}
	}
	// The headless row carries its mode on its OWN line — a mode column that only ever says
	// "interactive" would still pass a whole-output Contains check.
	headlessRow := rowFor(t, got, "claude-headless-2")
	if !strings.Contains(headlessRow, "headless") {
		t.Errorf("the headless row must carry mode=headless; got %q", headlessRow)
	}
	interactiveRow := rowFor(t, got, "claude-1")
	if !strings.Contains(interactiveRow, "interactive") {
		t.Errorf("the interactive row must carry mode=interactive; got %q", interactiveRow)
	}
}

// The human render carries the full column vocabulary (kept consistent with renderStatus), renders
// the cwd relative-under-/work through the shared displayCwd, and the last activity through the
// shared humanizer.
func TestListHumanRendersSharedHelpers(t *testing.T) {
	d, out, _ := listDepsFor(&fakeClient{listResp: bothKinds()})
	List(d, false)
	got := out.String()

	for _, want := range []string{"Session", "Mode", "State", "Directory", "Last activity", "Title"} {
		if !strings.Contains(got, want) {
			t.Errorf("header missing the %q column; got:\n%s", want, got)
		}
	}
	// displayCwd strips the /work prefix (D087) — the row shows the relative form, not the absolute.
	row := rowFor(t, got, "claude-1")
	if !strings.Contains(row, "KubeCoder") || strings.Contains(row, "/work/KubeCoder") {
		t.Errorf("cwd must render relative-under-/work via displayCwd; got %q", row)
	}
	// humanize renders the relative age: 5 minutes before the frozen now.
	if !strings.Contains(row, "5 minutes ago") {
		t.Errorf("last activity must render via the shared humanizer (want %q); got %q", "5 minutes ago", row)
	}
	if !strings.Contains(rowFor(t, got, "claude-headless-2"), "2 hours ago") {
		t.Errorf("the headless row's last activity must humanize too; got:\n%s", got)
	}
	// Each row's title trails: the transcript-derived one and the name fallback, both verbatim.
	if !strings.Contains(row, "Fix the flaky picker test") {
		t.Errorf("the title must render on the row; got %q", row)
	}
}

// The columns actually ALIGN: every column but the trailing free-text title starts at the same
// offset on every line, including the header. Names of very different widths are the interesting
// case — a naive single-space join would drift.
func TestListHumanColumnsAlign(t *testing.T) {
	d, out, _ := listDepsFor(&fakeClient{listResp: bothKinds()})
	List(d, false)

	lines := strings.Split(strings.TrimRight(out.String(), "\n"), "\n")
	if len(lines) != 3 {
		t.Fatalf("want a header + 2 rows, got %d lines:\n%s", len(lines), out.String())
	}

	// Each column's start offset is taken from the HEADER, then each row's cell is asserted to begin
	// exactly there. Anchoring at the offset (rather than searching for the value) is what makes this
	// falsifiable: "headless" also occurs inside the name "claude-headless-2", so a search would
	// happily match the wrong column. The name column is the alignment's forcing case — the two names
	// differ in width, so an unpadded join would drift every later column on the second row.
	for _, col := range []struct {
		header string
		cells  []string // one per data row, in render order
	}{
		{"Mode", []string{"interactive", "headless"}},
		{"State", []string{"running", "stopped"}},
		{"Directory", []string{"KubeCoder", "HelmCharts"}},
		{"Last activity", []string{"5 minutes ago", "2 hours ago"}},
	} {
		at := strings.Index(lines[0], col.header)
		if at < 0 {
			t.Fatalf("header %q absent from %q", col.header, lines[0])
		}
		for i, cell := range col.cells {
			row := lines[i+1]
			if len(row) < at || !strings.HasPrefix(row[at:], cell) {
				t.Errorf("column %q must start at the header's offset %d on every row: row %q does not carry %q there",
					col.header, at, row, cell)
			}
		}
	}
}

// R2 (slice 098): cells are measured in RUNES, so a multi-byte cell pads to the same column count as
// an ASCII one and no later column on its row drifts. Byte measurement is what this falsifies: the
// name `claude-café` is 12 bytes for 11 rendered columns, so a byte-measured width pads it one column
// short and shifts every later column on that row left.
func TestListHumanColumnsAlignWithMultiByteCells(t *testing.T) {
	resp := bothKinds()
	resp.Sessions[0].Name = "claude-café"  // 11 runes, 12 bytes
	resp.Sessions[0].Cwd = "/work/Küche"   // renders as `Küche`: 5 runes, 6 bytes
	resp.Sessions[0].Title = "naïve title" // the trailing column: never measured, still verbatim

	d, out, _ := listDepsFor(&fakeClient{listResp: resp})
	List(d, false)

	lines := strings.Split(strings.TrimRight(out.String(), "\n"), "\n")
	if len(lines) != 3 {
		t.Fatalf("want a header + 2 rows, got %d lines:\n%s", len(lines), out.String())
	}
	for _, col := range []struct {
		header string
		cells  []string // one per data row, in render order
	}{
		{"Mode", []string{"interactive", "headless"}}, // drifts if the name is byte-measured
		{"State", []string{"running", "stopped"}},
		{"Directory", []string{"Küche", "HelmCharts"}},
		{"Last activity", []string{"5 minutes ago", "2 hours ago"}}, // drifts if the cwd is byte-measured
		{"Title", []string{"naïve title", "claude-headless-2"}},
	} {
		at := runeOffset(t, lines[0], col.header)
		for i, cell := range col.cells {
			row := []rune(lines[i+1])
			if len(row) < at || !strings.HasPrefix(string(row[at:]), cell) {
				t.Errorf("column %q must start at the header's rune offset %d on every row: row %q does not carry %q there",
					col.header, at, lines[i+1], cell)
			}
		}
	}
}

// The title is the LAST column and trails UNPADDED: it begins at the header's own offset on every
// row, a title far wider than the header widens nothing (no other column drifts, no padding is
// emitted after it), and it renders verbatim. There is no absent case — the wire field is required
// and never empty.
func TestListHumanTitleTrailsUnpadded(t *testing.T) {
	long := strings.Repeat("a very long transcript-derived title ", 5)
	resp := bothKinds()
	resp.Sessions[0].Title = long

	d, out, _ := listDepsFor(&fakeClient{listResp: resp})
	List(d, false)
	got := out.String()

	lines := strings.Split(strings.TrimRight(got, "\n"), "\n")
	header := lines[0]
	at := strings.Index(header, "Title")
	if at < 0 {
		t.Fatalf("header %q missing the Title column", header)
	}
	if !strings.HasSuffix(strings.TrimRight(header, " "), "Title") {
		t.Errorf("Title must be the trailing column; header = %q", header)
	}
	row := rowFor(t, got, "claude-1")
	if len(row) < at || !strings.HasPrefix(row[at:], long[:len(long)-1]) {
		t.Errorf("the title must start at the header's offset %d and render verbatim; row = %q", at, row)
	}
	// The long title is never measured: the OTHER row is not padded out to its width.
	other := rowFor(t, got, "claude-headless-2")
	if other != strings.TrimRight(other, " ") {
		t.Errorf("no row may trail padding after the title column; got %q", other)
	}
}

// CT-12 (json): --output=json emits a BARE, indented JSON array — both kinds present, each with its
// mode — and never the human header/columns.
func TestListJSONIsBareIndentedArrayCrossKind(t *testing.T) {
	d, out, errb := listDepsFor(&fakeClient{listResp: bothKinds()})

	if code := List(d, true); code != 0 {
		t.Fatalf("List(json) exit = %d, want 0", code)
	}
	if errb.Len() != 0 {
		t.Errorf("stderr = %q, want empty", errb.String())
	}

	raw := out.String()
	if !strings.HasPrefix(strings.TrimSpace(raw), "[") {
		t.Errorf("json output must be a BARE array (no wrapping object); got:\n%s", raw)
	}
	if strings.Contains(raw, "Last activity") {
		t.Errorf("json output must not carry the human columns; got:\n%s", raw)
	}
	// Indented, two-space (the `kc project list` / `kc session status` convention).
	if !strings.Contains(raw, "\n  {") {
		t.Errorf("json output must be indented two spaces; got:\n%s", raw)
	}

	var views []contracts.SessionView
	if err := json.Unmarshal([]byte(raw), &views); err != nil {
		t.Fatalf("json output does not decode into []contracts.SessionView: %v\n%s", err, raw)
	}
	if len(views) != 2 {
		t.Fatalf("json rows = %d, want 2 (both kinds)", len(views))
	}
	if views[0].Mode != contracts.SessionModeInteractive || views[1].Mode != contracts.SessionModeHeadless {
		t.Errorf("json rows must carry their mode; got %q and %q", views[0].Mode, views[1].Mode)
	}
	// The daemon's order (most-recently-active first) is preserved, not re-sorted.
	if views[0].Name != "claude-1" || views[1].Name != "claude-headless-2" {
		t.Errorf("json rows = %q,%q; want the daemon's order preserved", views[0].Name, views[1].Name)
	}
}

// The `[]` vs `null` point, asserted on the BYTES: SessionListResponse.Sessions is omitempty, so an
// empty list decodes to a nil slice — which would encode to `null` without the normalisation. It must
// be `[]`, and must never be the human "no sessions" line.
func TestListJSONEmptyIsBracketsNotNull(t *testing.T) {
	d, out, errb := listDepsFor(&fakeClient{listResp: contracts.SessionListResponse{}})

	if code := List(d, true); code != 0 {
		t.Fatalf("List(json) exit = %d, want 0 on an empty list", code)
	}
	if got := out.String(); got != "[]\n" {
		t.Errorf("empty json output = %q, want %q (never null, never the human line)", got, "[]\n")
	}
	if errb.Len() != 0 {
		t.Errorf("stderr = %q, want empty", errb.String())
	}
}

// An empty list on the HUMAN path is the plain "no sessions" line on stdout, exit 0 (the
// `kc project list` precedent).
func TestListHumanEmptyPrintsNoSessions(t *testing.T) {
	d, out, errb := listDepsFor(&fakeClient{listResp: contracts.SessionListResponse{}})

	if code := List(d, false); code != 0 {
		t.Fatalf("List exit = %d, want 0 on an empty list", code)
	}
	if got := out.String(); got != "no sessions\n" {
		t.Errorf("empty human output = %q, want %q", got, "no sessions\n")
	}
	if errb.Len() != 0 {
		t.Errorf("stderr = %q, want empty (an empty list is not an error)", errb.String())
	}
}

// A list failure (daemon unreachable / transport error) is a clear stderr line + a non-zero exit, in
// BOTH formats — matching the existing `failed to list sessions:` idiom. Nothing is printed to stdout
// (a json consumer must not get a half-written array).
func TestListFailurePrintsAndExitsNonZero(t *testing.T) {
	for _, jsonOutput := range []bool{false, true} {
		d, out, errb := listDepsFor(&fakeClient{listErr: errors.New("daemon down")})

		code := List(d, jsonOutput)
		if code == 0 {
			t.Errorf("List(json=%v) exit = 0, want non-zero on a list failure", jsonOutput)
		}
		if !strings.Contains(errb.String(), "failed to list sessions:") || !strings.Contains(errb.String(), "daemon down") {
			t.Errorf("List(json=%v) stderr = %q, want the failed-to-list line naming the cause", jsonOutput, errb.String())
		}
		if out.Len() != 0 {
			t.Errorf("List(json=%v) stdout = %q, want nothing on the failure path", jsonOutput, out.String())
		}
	}
}

// runeOffset returns the rune (not byte) index at which sub begins in line, failing when absent — the
// offset a column's cells must start at once widths are measured in runes.
func runeOffset(t *testing.T, line, sub string) int {
	t.Helper()
	at := strings.Index(line, sub)
	if at < 0 {
		t.Fatalf("%q absent from %q", sub, line)
	}
	return utf8.RuneCountInString(line[:at])
}

// rowFor returns the single rendered line naming the given session, failing the test when absent.
func rowFor(t *testing.T, rendered, name string) string {
	t.Helper()
	for _, line := range strings.Split(rendered, "\n") {
		if strings.HasPrefix(line, name+" ") || line == name {
			return line
		}
	}
	t.Fatalf("no row for session %q in:\n%s", name, rendered)
	return ""
}
