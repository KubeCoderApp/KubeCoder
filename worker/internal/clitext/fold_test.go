package clitext

import (
	"fmt"
	"reflect"
	"strings"
	"testing"
	"unicode/utf8"
)

// What the fold measures is the ROW, indent included: under a four-space indent a 76-rune source
// line comes back whole and a 77-rune one folds, so an author who wraps a source at 76 fits wherever
// it lands. The literals are pinned here rather than read from maxWidth — a test that follows the
// constant wherever it moves pins nothing.
func TestFoldBudgetIs80MinusTheIndent(t *testing.T) {
	// 76 runes, carrying a double space: a line that short-circuits comes back with its whitespace
	// intact, while one routed through the fold would have that run collapsed.
	fits := strings.Repeat("ab ", 23) + "abc  ef"
	if got := utf8.RuneCountInString(fits); got != 76 {
		t.Fatalf("fixture is %d runes, want 76", got)
	}
	if got := Fold("    ", fits); !reflect.DeepEqual(got, []string{"    " + fits}) {
		t.Errorf("76 runes under a four-space indent is an 80-column row and must not fold; got %q", got)
	}
	if got := Fold("    ", fits+" x"); len(got) < 2 {
		t.Errorf("78 runes under a four-space indent passes 80 and must fold; got %q", got)
	}
	// The same source line at the shallower indent still fits, and two more runes fit with it.
	if got := Fold("  ", fits+" x"); !reflect.DeepEqual(got, []string{"  " + fits + " x"}) {
		t.Errorf("78 runes under a two-space indent is an 80-column row and must not fold; got %q", got)
	}
}

// Every row a fold emits carries the caller's indent and fits 80 columns as rendered, at every indent
// the two commands print at.
func TestFoldedRowsFitEightyAsRendered(t *testing.T) {
	long := strings.TrimSpace(strings.Repeat("alpha beta gamma delta ", 12))
	for _, indent := range []string{"", "  ", "    "} {
		got := Fold(indent, long)
		if len(got) < 2 {
			t.Fatalf("a %d-rune line must fold; got %q", utf8.RuneCountInString(long), got)
		}
		for _, row := range got {
			if !strings.HasPrefix(row, indent) {
				t.Errorf("every row carries the caller's indent %q; got %q", indent, row)
			}
			if n := utf8.RuneCountInString(row); n > 80 {
				t.Errorf("rendered row is %d columns, want <= 80: %q", n, row)
			}
		}
	}
}

// The fold breaks at words: they come back in order, nothing added and nothing dropped.
func TestFoldBreaksAtWords(t *testing.T) {
	long := strings.TrimSpace(strings.Repeat("alpha beta gamma delta ", 12))
	got := Fold("    ", long)
	var pieces []string
	for _, row := range got {
		pieces = append(pieces, strings.TrimPrefix(row, "    "))
	}
	if joined := strings.Join(pieces, " "); joined != long {
		t.Errorf("folding must preserve the words in order; got %q", joined)
	}
}

// A word wider than the budget takes a row of its own, uncut and overrunning 80 — an operator's URL
// or credential stays copy-pasteable.
func TestFoldNeverCutsAWord(t *testing.T) {
	url := "https://" + strings.Repeat("x", 90) + ".example.com"
	got := Fold("    ", "see "+url+" for details")
	found := false
	for _, row := range got {
		if row == "    "+url {
			found = true
		}
	}
	if !found {
		t.Errorf("the over-long word must stand alone and uncut; got %q", got)
	}
}

// Only the rows that pass the budget fold; the short lines around them are untouched, so a blurb
// hand-wrapped at the source renders as authored.
func TestFoldLeavesShortLinesInAMultiLineBody(t *testing.T) {
	body := "short one\n" + strings.Repeat("word ", 30) + "\nshort two"
	got := Fold("  ", body)
	if got[0] != "  short one" || got[len(got)-1] != "  short two" {
		t.Errorf("short lines must survive verbatim and in place; got %q", got)
	}
	if len(got) < 4 {
		t.Errorf("the long middle line must have folded; got %q", got)
	}
}

// A source line's OWN leading indent is carried onto its continuation rows, under the caller's.
func TestFoldCarriesTheIndent(t *testing.T) {
	got := Fold("  ", "  - "+strings.TrimSpace(strings.Repeat("item ", 30)))
	if len(got) < 2 {
		t.Fatalf("want a folded line; got %q", got)
	}
	if !strings.HasPrefix(got[0], "    - ") {
		t.Errorf("the first row is the caller's indent plus the source line; got %q", got[0])
	}
	for _, row := range got[1:] {
		if !strings.HasPrefix(row, "    item") {
			t.Errorf("continuation rows keep the caller's indent plus the source's; got %q", row)
		}
	}
}

// Width is a rune count, not a byte count: 80 accented letters are 160 bytes and must not fold.
func TestFoldMeasuresRunes(t *testing.T) {
	line := strings.Repeat("é", 80)
	if got := Fold("", line); !reflect.DeepEqual(got, []string{line}) {
		t.Errorf("80 runes must not fold whatever bytes they take; got %q", got)
	}
}

// An empty body is one empty row — the callers decide what `(none)` means, not the fold.
func TestFoldEmpty(t *testing.T) {
	if got := Fold("  ", ""); !reflect.DeepEqual(got, []string{"  "}) {
		t.Errorf("Fold(\"  \", \"\") = %q, want one indented empty row", got)
	}
}

// The fold packs to exactly the row budget: not a column less, not a column more. The tests above pin
// the threshold and an upper bound, both of which a fold packing at any narrower width still
// satisfies — this one pins the number itself, from both sides.
func TestFoldPacksToExactlyTheRowBudget(t *testing.T) {
	// 33 words of 6 runes under a four-space indent: a greedy pack at 76 takes exactly 11 per row
	// (11*6 + 10 = 76), so the output is three rows of exactly 80 columns as rendered. Packing at
	// anything under 76 takes 10 or fewer and the rows below stop matching.
	words := make([]string, 33)
	for i := range words {
		words[i] = fmt.Sprintf("word%02d", i)
	}
	want := []string{
		"    " + strings.Join(words[0:11], " "),
		"    " + strings.Join(words[11:22], " "),
		"    " + strings.Join(words[22:33], " "),
	}
	for _, row := range want {
		if n := utf8.RuneCountInString(row); n != 80 {
			t.Fatalf("fixture row is %d runes, want 80: %q", n, row)
		}
	}
	if got := Fold("    ", strings.Join(words, " ")); !reflect.DeepEqual(got, want) {
		t.Errorf("folded rows must be packed to the budget; got %q, want %q", got, want)
	}

	// 39 one-rune words under the same indent: the widths a greedy pack can land on here are odd, so
	// a fold one column wider than the budget would emit the whole 77-rune line as a single 81-column
	// row instead of breaking at 75.
	ones := strings.Fields(strings.Repeat("a ", 39))
	wantOnes := []string{"    " + strings.Join(ones[:38], " "), "    a"}
	if got := Fold("    ", strings.Join(ones, " ")); !reflect.DeepEqual(got, wantOnes) {
		t.Errorf("a row must never pass 80 columns; got %q, want %q", got, wantOnes)
	}
}
