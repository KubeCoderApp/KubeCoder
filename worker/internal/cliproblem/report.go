// Package cliproblem renders the controller's RFC 9457 problem document for the person at the `kc`
// prompt. Every `kc` command that dials surface ① shares it, so a controller refusal reads the same
// way whichever verb met it: the controller's own title, then the detail that carries the refusal's
// substance — a refused restart carries the whole composition error, and the dev fixes the file from
// that text without leaving the pod.
//
// The status code is the LAST resort, never the first answer: it is printed only for an answer that
// carried no problem document at all (a proxy's bare 503), where it is the only thing there is to
// say.
package cliproblem

import (
	"fmt"
	"io"
)

// Line is the one-line summary of a refused answer: the controller's title, or the bare status code
// when the answer carried no problem document. A command that renders a table (`kc status`) places
// it itself; the lead-line commands go through Report.
func Line(title string, httpStatus int) string {
	if title == "" {
		return fmt.Sprintf("the controller answered %d", httpStatus)
	}
	return title
}

// Report writes the failure to a CLI's error sink as "<lead>: <summary>", then the detail on its own
// line(s). The argument order mirrors the controller response fields it is called with: title,
// detail, status.
func Report(w io.Writer, lead, title, detail string, httpStatus int) {
	fmt.Fprintf(w, "%s: %s\n", lead, Line(title, httpStatus))
	if detail != "" {
		fmt.Fprintln(w, detail)
	}
}
