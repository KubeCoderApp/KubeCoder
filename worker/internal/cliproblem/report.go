// Package cliproblem renders the controller's RFC 9457 problem document for the person at the `kc`
// prompt. Every `kc` command that dials surface ① shares it, so a controller refusal reads the same
// way whichever verb met it: the controller's own title, then the detail that carries the refusal's
// substance — a refused restart carries the whole composition error, and the dev fixes the file from
// that text without leaving the pod.
//
// The status code is the LAST resort, never the first answer: it is printed only for an answer that
// carried no problem document at all, where it is the only thing there is to say. A document-less
// 503 does not reach it — that answer is unreachable rather than refused, and Unavailable is what
// every verb says for it.
//
// It renders the decoded controllerclient.Problem whole, so a refusal whose substance is in
// extension members rather than in prose — the at-cap `admission-blocked`, which carries no detail
// at all — reads the same way at every verb that meets it.
package cliproblem

import (
	"fmt"
	"io"

	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

// Unavailable is the cause every controller-talking verb gives for a 503 that carried no problem
// document: a bare 503 from in front of the controller rather than a refusal it composed. Nothing
// considered the request, which is why the verbs with a 5 arm exit 5 and the read verbs name it as
// unreachable instead of quoting a status.
const Unavailable = "a bare 503 with no problem document — nothing considered the request"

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
// line(s), then whatever the problem's extension members say that its prose does not.
func Report(w io.Writer, lead string, p controllerclient.Problem, httpStatus int) {
	fmt.Fprintf(w, "%s: %s\n", lead, Line(p.Title, httpStatus))
	if p.Detail != "" {
		fmt.Fprintln(w, p.Detail)
	}
	if line := capacityLine(p); line != "" {
		fmt.Fprintln(w, line)
	}
}

// capacityLine renders the at-cap refusal's substance, which lives entirely in its three extension
// members: the controller passes NO detail for it, so a caller reading only title and detail shows
// a bare "node X is at its environment limit" and never says how many. The wording is the one
// already in service on the bot. The OTHER `admission-blocked` refusal — a node with no configured
// cap — carries a detail and only `node`, and renders through that detail instead.
func capacityLine(p controllerclient.Problem) string {
	if p.Type != "admission-blocked" || p.Node == "" || p.RunningEnvironments == nil || p.MaxEnvironments == nil {
		return ""
	}
	return fmt.Sprintf("Node %s is at capacity (%d/%d).", p.Node, *p.RunningEnvironments, *p.MaxEnvironments)
}
