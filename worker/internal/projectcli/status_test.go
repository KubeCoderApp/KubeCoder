package projectcli

import (
	"regexp"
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
		tag  statusTag
		want string
	}{
		// width(20) - trailing(1) - tag(8) - len("a: b")(4) = 7 spaces of padding.
		{"a", "b", statusOK, "a: b" + sp(7) + statusOK.text + " "},
		{"a", "b", statusFailed, "a: b" + sp(7) + statusFailed.text + " "},
		{"root", "x", statusOK, "root: x    [  OK  ] "}, // fully literal: 4 spaces of padding
		// Exact fit: the prefix (10 cols) is exactly long enough to leave the minimum one-space gap.
		{"a", "1234567", statusOK, "a: 1234567 " + statusOK.text + " "},
	}
	for _, c := range cases {
		got := statusLine(width, false, c.comp, c.stmt, c.tag)
		if got != c.want {
			t.Errorf("statusLine(%d, %q, %q, %q) = %q, want %q", width, c.comp, c.stmt, c.tag.text, got, c.want)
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
// so the hand-rolled padding would be one short and the tag would sit one column left of the others'.
func TestStatusLineMeasuresRunesNotBytes(t *testing.T) {
	const width = 20
	// width(20) - trailing(1) - tag(8) - "a: café"(7 runes) = 4 spaces of padding.
	want := "a: café" + sp(4) + statusOK.text + " "
	got := statusLine(width, false, "a", "café", statusOK)
	if got != want {
		t.Fatalf("statusLine(%d, %q, %q) = %q, want %q", width, "a", "café", got, want)
	}
	if n := utf8.RuneCountInString(got); n != width {
		t.Errorf("line %q spans %d columns, want the full width %d", got, n, width)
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
			got := statusLine(c.width, false, c.comp, c.stmt, statusOK)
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
	want := "alpha: a1" + sp(22) + statusOK.text + " \n" +
		"alpha: a-much-longer-statement" + sp(1) + statusOK.text + " \n" +
		"beta: b1" + sp(23) + statusOK.text + " \n"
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
	want := "alpha: a1" + sp(22) + statusOK.text + " \n" +
		"alpha: a-much-longer-statement" + sp(1) + statusFailed.text + " \n" +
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

// stripSGR removes every SGR escape sequence from s, so a coloured line can be compared against the
// uncoloured one it must lay out identically.
var sgrPattern = regexp.MustCompile("\x1b\\[[0-9;]*m")

func stripSGR(s string) string { return sgrPattern.ReplaceAllString(s, "") }

// Which colour each marker carries, written out as the literal SGR sequences rather than through
// the constants the render path uses: 32 is green and 31 is red in basic ANSI (ECMA-48 SGR), so
// swapping the two markers' colours turns this red.
func TestStatusTagsRenderGreenOKAndRedFailed(t *testing.T) {
	cases := []struct {
		tag  statusTag
		want string
	}{
		{statusOK, "\x1b[32m[  OK  ]\x1b[0m"},
		{statusFailed, "\x1b[31m[FAILED]\x1b[0m"},
	}
	for _, c := range cases {
		if got := c.tag.render(true); got != c.want {
			t.Errorf("%q.render(true) = %q, want %q", c.tag.text, got, c.want)
		}
	}
}

// Colour wraps the tag and touches nothing else: at the same width the padding is byte-identical to
// the uncoloured line, so stripping the escapes gives that line back exactly.
func TestStatusLineColorsTheTagWithoutRelayout(t *testing.T) {
	const width = 20
	cases := []struct {
		tag  statusTag
		want string
	}{
		{statusOK, "a: b" + sp(7) + sgrGreen + "[  OK  ]" + sgrReset + " "},
		{statusFailed, "a: b" + sp(7) + sgrRed + "[FAILED]" + sgrReset + " "},
	}
	for _, c := range cases {
		got := statusLine(width, true, "a", "b", c.tag)
		if got != c.want {
			t.Errorf("statusLine(%d, true, %q, %q, %q) = %q, want %q", width, "a", "b", c.tag.text, got, c.want)
		}
		if plain, uncoloured := stripSGR(got), statusLine(width, false, "a", "b", c.tag); plain != uncoloured {
			t.Errorf("stripped line %q, want the uncoloured line %q", plain, uncoloured)
		}
	}
}

// The fixed-gap fallback colours the tag too — colour is a property of the writer, not of the layout
// that was selected.
func TestStatusLineColorsTheFallbackLayout(t *testing.T) {
	got := statusLine(0, true, "alpha", "a1", statusFailed)
	want := "alpha: a1" + statusGap + sgrRed + "[FAILED]" + sgrReset
	if got != want {
		t.Fatalf("statusLine(0, true, ...) = %q, want %q", got, want)
	}
}

// End-to-end through the runner with a colour-capable Deps: both markers are coloured, and stripping
// the escapes from the transcript leaves the uncoloured transcript byte-for-byte.
func TestRunVerbColorsMarkersWhenDepsCarriesColor(t *testing.T) {
	r := &fakeRunner{
		fail: map[string]bool{"a-much-longer-statement": true},
		out:  map[string]string{"a-much-longer-statement": "boom-trace\n"},
	}
	d, out, _ := depsFor(raggedYAML, r)
	d.Width = alignWidth
	d.Color = true

	if code := RunVerb(d, VerbBuild, nil, false); code != exitError {
		t.Fatalf("exit = %d, want %d", code, exitError)
	}
	want := "alpha: a1" + sp(22) + sgrGreen + statusOK.text + sgrReset + " \n" +
		"alpha: a-much-longer-statement" + sp(1) + sgrRed + statusFailed.text + sgrReset + " \n" +
		"boom-trace\n"
	if out.String() != want {
		t.Fatalf("transcript =\n%q\nwant\n%q", out.String(), want)
	}

	uncoloured, plainOut, _ := depsFor(raggedYAML, &fakeRunner{
		fail: map[string]bool{"a-much-longer-statement": true},
		out:  map[string]string{"a-much-longer-statement": "boom-trace\n"},
	})
	uncoloured.Width = alignWidth
	RunVerb(uncoloured, VerbBuild, nil, false)
	if got := stripSGR(out.String()); got != plainOut.String() {
		t.Fatalf("stripped transcript =\n%q\nwant the uncoloured transcript\n%q", got, plainOut.String())
	}
}

// A Deps that carries no colour — a pipe, a redirect, the remote fan-out's capture buffer, every test
// literal — emits not one escape byte, at either layout.
func TestRunVerbWithoutColorEmitsNoEscapes(t *testing.T) {
	for _, width := range []int{0, alignWidth} {
		r := &fakeRunner{fail: map[string]bool{"a-much-longer-statement": true}}
		d, out, _ := depsFor(raggedYAML, r)
		d.Width = width

		RunVerb(d, VerbBuild, nil, false)
		if strings.ContainsRune(out.String(), 0x1b) {
			t.Errorf("width %d: transcript %q carries an escape byte", width, out.String())
		}
	}
}
