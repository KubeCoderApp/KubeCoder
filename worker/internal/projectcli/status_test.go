package projectcli

import (
	"strings"
	"testing"
	"unicode/utf8"
)

// sp is a run of n spaces — the expected padding, written as an explicit count so an expectation is
// never a hand-counted run of blanks.
func sp(n int) string { return strings.Repeat(" ", n) }

// statusLine's right-aligned layout: the tag's closing `]` lands one column short of the width, a
// single space follows it, and both tags land in the SAME column whatever the statement's length.
func TestStatusLineRightAligned(t *testing.T) {
	const width = 20
	cases := []struct {
		comp string
		stmt string
		tag  string
		want string
	}{
		// width(20) - trailing(1) - tag(8) - len("a: b")(4) = 7 spaces of padding.
		{"a", "b", statusOK, "a: b" + sp(7) + statusOK + " "},
		{"a", "b", statusFailed, "a: b" + sp(7) + statusFailed + " "},
		{"root", "x", statusOK, "root: x    [  OK  ] "}, // fully literal: 4 spaces of padding
		// Exact fit: the prefix (10 cols) is exactly long enough to leave the minimum one-space gap.
		{"a", "1234567", statusOK, "a: 1234567 " + statusOK + " "},
	}
	for _, c := range cases {
		got := statusLine(width, c.comp, c.stmt, c.tag)
		if got != c.want {
			t.Errorf("statusLine(%d, %q, %q, %q) = %q, want %q", width, c.comp, c.stmt, c.tag, got, c.want)
		}
		if len(got) != width {
			t.Errorf("line %q has length %d, want the full width %d", got, len(got), width)
		}
		if got[width-2] != ']' || got[width-1] != ' ' {
			t.Errorf("line %q must end with the closing ] one column short of the right edge", got)
		}
	}
}

// R2 (slice 098): the prefix is measured in RUNES against the terminal's COLUMN count, so a statement
// carrying multi-byte runes (a statement comes straight from the user's project.yaml) still lands its
// tag in the shared column. Byte measurement is what this falsifies: `café` is 5 bytes for 4 columns,
// so the padding would be one short and the tag would sit one column left of the other rows'.
func TestStatusLineMeasuresRunesNotBytes(t *testing.T) {
	const width = 20
	// width(20) - trailing(1) - tag(8) - "a: café"(7 runes) = 4 spaces of padding.
	want := "a: café" + sp(4) + statusOK + " "
	got := statusLine(width, "a", "café", statusOK)
	if got != want {
		t.Fatalf("statusLine(%d, %q, %q) = %q, want %q", width, "a", "café", got, want)
	}
	if n := utf8.RuneCountInString(got); n != width {
		t.Errorf("line %q spans %d columns, want the full width %d", got, n, width)
	}
	// The ASCII line of the same rendered length pads identically — the two tags share one column.
	if ascii := statusLine(width, "a", "cafe4", statusOK); utf8.RuneCountInString(ascii) != utf8.RuneCountInString(got) {
		t.Errorf("multi-byte and ASCII prefixes of equal column count must align: %q vs %q", got, ascii)
	}
}

// A prefix that does not fit the width (even at the minimum gap), or a degenerate width, falls back
// to the fixed-gap layout: no negative padding, no panic, and the statement text survives whole.
func TestStatusLineFallbacks(t *testing.T) {
	cases := []struct {
		name  string
		width int
		comp  string
		stmt  string
		want  string
	}{
		{"no width (the no-TTY / fan-out signal)", 0, "alpha", "a1", "alpha: a1    [  OK  ]"},
		{"negative width", -5, "alpha", "a1", "alpha: a1    [  OK  ]"},
		{"width below the tag itself", 4, "alpha", "a1", "alpha: a1    [  OK  ]"},
		// One column tighter than TestStatusLineRightAligned's exact fit ⇒ the gap no longer fits.
		{"one past the exact fit", 20, "a", "12345678", "a: 12345678    [  OK  ]"},
		{"prefix far longer than the width", 20, "backend", strings.Repeat("x", 40),
			"backend: " + strings.Repeat("x", 40) + "    [  OK  ]"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got := statusLine(c.width, c.comp, c.stmt, statusOK)
			if got != c.want {
				t.Errorf("statusLine(%d, %q, %q) = %q, want the fixed-gap fallback %q", c.width, c.comp, c.stmt, got, c.want)
			}
			if !strings.Contains(got, c.stmt) {
				t.Errorf("line %q dropped or truncated the statement %q", got, c.stmt)
			}
		})
	}
}

const raggedYAML = `
projects:
  alpha:
    build:
    - a1
    - a-much-longer-statement
  beta:
    build: b1
`

// The three raggedYAML prefixes, and the padding each needs at width 40 (40 - 1 trailing - 8 tag):
//
//	"alpha: a1"                     →  9 cols → 22 spaces
//	"alpha: a-much-longer-statement" → 30 cols →  1 space
//	"beta: b1"                      →  8 cols → 23 spaces
const alignWidth = 40

// End-to-end through the runner: with a width on Deps every status line is padded to that width and
// the markers stack in ONE column — the point of the change (statements of differing lengths).
func TestRunVerbAlignsMarkersAtInjectedWidth(t *testing.T) {
	r := &fakeRunner{}
	d, out, _ := depsFor(raggedYAML, r)
	d.Width = alignWidth

	if code := RunVerb(d, VerbBuild, nil, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	want := "alpha: a1" + sp(22) + statusOK + " \n" +
		"alpha: a-much-longer-statement" + sp(1) + statusOK + " \n" +
		"beta: b1" + sp(23) + statusOK + " \n"
	if out.String() != want {
		t.Fatalf("transcript =\n%q\nwant\n%q", out.String(), want)
	}
	for _, line := range strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n") {
		if len(line) != alignWidth {
			t.Errorf("line %q has length %d, want %d (markers must share one column)", line, len(line), alignWidth)
		}
	}
}

// The [FAILED] marker aligns in the same column as [  OK  ] (same tag length, same padding base), and
// the failure form is otherwise unchanged: the status line, then the command's output, then stop.
func TestRunVerbAlignsFailedMarker(t *testing.T) {
	r := &fakeRunner{
		fail: map[string]bool{"a-much-longer-statement": true},
		out:  map[string]string{"a-much-longer-statement": "boom-trace\n"},
	}
	d, out, _ := depsFor(raggedYAML, r)
	d.Width = alignWidth

	if code := RunVerb(d, VerbBuild, nil, false); code != exitError {
		t.Fatalf("exit = %d, want %d", code, exitError)
	}
	want := "alpha: a1" + sp(22) + statusOK + " \n" +
		"alpha: a-much-longer-statement" + sp(1) + statusFailed + " \n" +
		"boom-trace\n"
	if out.String() != want {
		t.Fatalf("transcript =\n%q\nwant\n%q", out.String(), want)
	}
}

// With NO width on Deps (a pipe, a redirect, the remote fan-out, every existing test literal) the
// transcript is byte-for-byte the historical fixed-gap layout — no padding, no trailing space.
func TestRunVerbWithoutWidthIsByteIdenticalToTheFixedGapLayout(t *testing.T) {
	r := &fakeRunner{}
	d, out, _ := depsFor(raggedYAML, r)

	if code := RunVerb(d, VerbBuild, nil, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	want := "alpha: a1    [  OK  ]\n" +
		"alpha: a-much-longer-statement    [  OK  ]\n" +
		"beta: b1    [  OK  ]\n"
	if out.String() != want {
		t.Fatalf("transcript =\n%q\nwant\n%q", out.String(), want)
	}
}
