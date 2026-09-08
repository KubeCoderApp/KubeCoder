// Package clitext shapes operator-authored free text for `kc`'s human output. Its one job is the
// 80-column fold shared by the two commands that print text KubeCoder does not own — `kc env
// describe`'s instruction blurbs and `kc catalog`'s entry descriptions. The width is a fixed policy,
// not a measurement (D253): the fold consults no terminal and no environment, so a blurb reads the same
// however wide the window is and whether or not the writer is a terminal at all.
package clitext

import (
	"strings"
	"unicode/utf8"
)

// maxWidth is the column count a rendered row is bounded at, the caller's indent included.
const maxWidth = 80

// Fold splits text on newlines and returns the rows to print, each already carrying indent: the
// budget a line folds at is maxWidth less that indent's own width, so what is measured is the row as
// it renders rather than the source line alone. One number therefore covers every site — a source
// wrapped at 76 fits under the deepest indent either command prints at, four columns.
func Fold(indent, text string) []string {
	width := maxWidth - utf8.RuneCountInString(indent)
	lines := strings.Split(text, "\n")
	out := make([]string, 0, len(lines))
	for _, line := range lines {
		for _, piece := range foldLine(line, width) {
			out = append(out, indent+piece)
		}
	}
	return out
}

// foldLine breaks one over-long line at whitespace, carrying its leading indent onto every piece so
// an indented bullet keeps its shape, and collapsing the runs of whitespace it splits on to single
// spaces. Both only ever touch a line that was going to be rewritten anyway: one that fits is
// returned as it arrived. A word that does not fit the width takes a line of its own rather than
// being cut: a URL or a blurb-carried credential (D147, Option A) must survive the fold intact and
// stay copy-pasteable.
func foldLine(line string, width int) []string {
	if utf8.RuneCountInString(line) <= width {
		return []string{line}
	}
	indent := line[:len(line)-len(strings.TrimLeft(line, " \t"))]
	indentW := utf8.RuneCountInString(indent)

	var folded []string
	cur := ""
	for _, word := range strings.Fields(line) {
		switch {
		case cur == "":
			cur = word
		case indentW+utf8.RuneCountInString(cur)+1+utf8.RuneCountInString(word) <= width:
			cur += " " + word
		default:
			folded = append(folded, indent+cur)
			cur = word
		}
	}
	return append(folded, indent+cur)
}
