package clitext

import (
	"fmt"
	"reflect"
	"strings"
	"testing"
	"unicode/utf8"
)

// The threshold is the source line's own rune count: 80 passes through byte-identical, 81 folds. The
// literal 80 is pinned here rather than read from foldWidth — a test that follows the constant
// wherever it moves pins nothing.
func TestFoldThresholdIs80(t *testing.T) {
	// 80 runes, carrying a double space: a line that short-circuits comes back byte-identical, while
	// one routed through the fold would have its whitespace run collapsed.
	fits := strings.Repeat("ab ", 25) + "x  yz"
	if got := utf8.RuneCountInString(fits); got != 80 {
		t.Fatalf("fixture is %d runes, want 80", got)
	}
	if got := Fold(fits); !reflect.DeepEqual(got, []string{fits}) {
		t.Errorf("an 80-column line must be emitted unchanged; got %q", got)
	}

	over := fits + " and more" // 89 runes
	if got := Fold(over); len(got) < 2 {
		t.Errorf("a line past 80 columns must fold; got %q", got)
	}
}

// Every piece of a folded line fits the width, the words are joined back in order, and nothing is
// added or dropped.
func TestFoldBreaksAtWords(t *testing.T) {
	long := strings.TrimSpace(strings.Repeat("alpha beta gamma delta ", 12))
	got := Fold(long)
	if len(got) < 2 {
		t.Fatalf("a %d-rune line must fold; got %q", utf8.RuneCountInString(long), got)
	}
	for _, line := range got {
		if n := utf8.RuneCountInString(line); n > 80 {
			t.Errorf("folded line is %d columns, want <= 80: %q", n, line)
		}
	}
	if joined := strings.Join(got, " "); joined != long {
		t.Errorf("folding must preserve the words in order; got %q", joined)
	}
}

// A word wider than the fold takes a line of its own, uncut — an operator's URL or credential stays
// copy-pasteable even when it overflows.
func TestFoldNeverCutsAWord(t *testing.T) {
	url := "https://" + strings.Repeat("x", 90) + ".example.com"
	got := Fold("see " + url + " for details")
	found := false
	for _, line := range got {
		if line == url {
			found = true
		}
	}
	if !found {
		t.Errorf("the over-long word must stand alone and uncut; got %q", got)
	}
}

// Only the over-long lines of a multi-line body fold; the short ones around them are untouched, so a
// blurb hand-wrapped at the source renders as authored.
func TestFoldLeavesShortLinesInAMultiLineBody(t *testing.T) {
	body := "short one\n" + strings.Repeat("word ", 30) + "\nshort two"
	got := Fold(body)
	if got[0] != "short one" || got[len(got)-1] != "short two" {
		t.Errorf("short lines must survive verbatim and in place; got %q", got)
	}
	if len(got) < 4 {
		t.Errorf("the long middle line must have folded; got %q", got)
	}
}

// The leading indent of a folded line is carried onto its continuation lines.
func TestFoldCarriesTheIndent(t *testing.T) {
	got := Fold("  - " + strings.TrimSpace(strings.Repeat("item ", 30)))
	if len(got) < 2 {
		t.Fatalf("want a folded line; got %q", got)
	}
	for _, line := range got[1:] {
		if !strings.HasPrefix(line, "  ") {
			t.Errorf("continuation lines keep the source indent; got %q", line)
		}
	}
}

// Width is a rune count, not a byte count: 80 accented letters are 160 bytes and must not fold.
func TestFoldMeasuresRunes(t *testing.T) {
	line := strings.Repeat("é", 80)
	if got := Fold(line); !reflect.DeepEqual(got, []string{line}) {
		t.Errorf("80 runes must not fold whatever bytes they take; got %q", got)
	}
}

// An empty body is one empty line — the callers decide what `(none)` means, not the fold.
func TestFoldEmpty(t *testing.T) {
	if got := Fold(""); !reflect.DeepEqual(got, []string{""}) {
		t.Errorf("Fold(\"\") = %q, want one empty line", got)
	}
}

// The fold packs to exactly 80 columns: not a column less, not a column more. The tests above pin
// the threshold and an upper bound, both of which a fold packing at any narrower width still
// satisfies — this one pins the number itself, from both sides.
func TestFoldPacksToExactly80(t *testing.T) {
	// 27 words of 8 runes: a greedy pack at 80 takes exactly 9 per line (9*8 + 8 spaces = 80), so
	// the output is three lines of exactly 80 columns. Packing at anything under 80 takes 8 or
	// fewer and the lines below stop matching.
	words := make([]string, 27)
	for i := range words {
		words[i] = fmt.Sprintf("word%04d", i)
	}
	want := []string{
		strings.Join(words[0:9], " "),
		strings.Join(words[9:18], " "),
		strings.Join(words[18:27], " "),
	}
	for _, line := range want {
		if n := utf8.RuneCountInString(line); n != 80 {
			t.Fatalf("fixture line is %d runes, want 80: %q", n, line)
		}
	}
	if got := Fold(strings.Join(words, " ")); !reflect.DeepEqual(got, want) {
		t.Errorf("folded pieces must be packed to 80 columns; got %q, want %q", got, want)
	}

	// 41 one-rune words: the widths a greedy pack can land on here are odd, so a fold one column
	// wider than 80 would emit the whole 81-rune line as a single piece instead of breaking at 79.
	ones := strings.Fields(strings.Repeat("a ", 41))
	wantOnes := []string{strings.Join(ones[:40], " "), "a"}
	if got := Fold(strings.Join(ones, " ")); !reflect.DeepEqual(got, wantOnes) {
		t.Errorf("a piece must never pass 80 columns; got %q, want %q", got, wantOnes)
	}
}
