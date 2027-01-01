// Package cliproblem renders the controller's RFC 9457 problem document for the person at the `kc`
// prompt. Every `kc` command that dials surface ① shares it, so a controller refusal reads the same
// way whichever verb met it: the controller's own title, then the detail that carries the refusal's
// substance — a refused restart carries the whole composition error, and the dev fixes the file from
// that text without leaving the pod.
//
// The status code is the LAST resort, never the first answer: it is printed only for a NON-2xx that
// carried no problem document at all, where it is the only thing there is to say. A document-less
// 503 is unreachable rather than refused, and Unavailable is what every verb says for it. A body the
// client could not decode is explained by the decode error, so the 200 it arrived with — a success
// code, which explains no failure — is not a summary this package can produce whatever a caller
// passes it.
//
// It renders the decoded controllerclient.Problem whole, so a refusal whose substance is in
// extension members rather than in prose — the at-cap `admission-blocked`, which carries no detail
// at all, and a request model's `validation-error`, whose reason is its `errors` list — reads the
// same way at every verb that meets it.
package cliproblem

import (
	"fmt"
	"io"
	"strings"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// Unavailable is the cause every controller-talking verb gives for a 503 that carried no problem
// document: a bare 503 from in front of the controller rather than a refusal it composed. Nothing
// considered the request, which is why the verbs with a 5 arm exit 5 and the read verbs name it as
// unreachable instead of quoting a status.
const Unavailable = "a bare 503 with no problem document — nothing considered the request"

// unreadable names the failure a decode error is: the controller answered, and `kc` could not read
// what it sent.
const unreadable = "the controller's answer could not be read"

// Line is the one-line summary of a failed answer, in the order that explains it: the controller's
// own title, then the error that made its answer unreadable, then the status code. err is the
// decode failure a caller's response carries (nil when the answer was read). The status arm is
// gated on a non-2xx, so no caller can offer a success code as a failure's explanation. A command
// that renders a table (`kc status`) places the summary itself; the lead-line commands go through
// Report.
func Line(title string, httpStatus int, err error) string {
	switch {
	case title != "":
		return title
	case err != nil:
		return fmt.Sprintf("%s: %v", unreadable, err)
	case httpStatus/100 != 2:
		return fmt.Sprintf("the controller answered %d", httpStatus)
	}
	return unreadable
}

// Report writes the failure to a CLI's error sink as "<lead>: <summary>", then the detail on its own
// line(s), then whatever the problem's extension members say that its prose does not.
func Report(w io.Writer, lead string, p controllerclient.Problem, httpStatus int, err error) {
	fmt.Fprintf(w, "%s: %s\n", lead, Line(p.Title, httpStatus, err))
	if p.Detail != "" {
		fmt.Fprintln(w, p.Detail)
	}
	if line := capacityLine(p); line != "" {
		fmt.Fprintln(w, line)
	}
	for _, e := range p.Errors {
		fmt.Fprintln(w, fieldErrorLine(e))
	}
}

// fieldErrorLine renders one failing field of a `validation-error` as "<field>: <reason>". Its loc
// opens with the part of the request the field sits in (`body`, `query`, …), which says nothing
// the verb's own flags do not, so a loc that goes on past it is named from the field.
func fieldErrorLine(e controllerclient.FieldError) string {
	loc := e.Loc
	if len(loc) > 1 {
		loc = loc[1:]
	}
	parts := make([]string, len(loc))
	for i, el := range loc {
		parts[i] = fmt.Sprint(el)
	}
	return fmt.Sprintf("%s: %s", strings.Join(parts, "."), e.Msg)
}

// capacityLine renders the at-cap refusal's substance, which lives entirely in its extension
// members: the controller passes NO detail for it, so a caller reading only title and detail shows
// a bare "node X is at its environment limit" and never says how many. The wording is the one
// already in service on the bot. The OTHER `admission-blocked` refusal — a node with no configured
// cap — carries a detail and only `node`, and renders through that detail instead.
func capacityLine(p controllerclient.Problem) string {
	if p.Type != string(contracts.ProblemTypeAdmissionBlocked) || p.Node == "" || p.RunningEnvironments == nil || p.MaxEnvironments == nil {
		return ""
	}
	figures := fmt.Sprintf("%d/%d", *p.RunningEnvironments, *p.MaxEnvironments)
	switch {
	case p.OverflowEnvironments == 1:
		figures += ", 1 on a timer overflow slot"
	case p.OverflowEnvironments > 1:
		figures += fmt.Sprintf(", %d on timer overflow slots", p.OverflowEnvironments)
	}
	if p.ExemptEnvironments > 0 {
		figures += fmt.Sprintf(", +%d exempt", p.ExemptEnvironments)
	}
	return fmt.Sprintf("Node %s is at capacity (%s).", p.Node, figures)
}
