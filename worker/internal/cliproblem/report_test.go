package cliproblem_test

import (
	"bytes"
	"errors"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// The controller's own words are what the user reads: its title on the lead line, its detail whole on
// its own line(s) — a multi-line composition error included.
func TestReportRendersTitleAndDetail(t *testing.T) {
	const detail = "services.postgres: unknown catalog entry 'postgres17'\nports[1].type: 'grpc' is not one of http|https|tcp|udp|tcp/udp"
	var buf bytes.Buffer

	cliproblem.Report(&buf, "restart refused", controllerclient.Problem{
		Document: true, Type: "validation-error", Title: ".kubecoder/config.yaml is invalid", Detail: detail,
	}, 422, nil)

	want := "restart refused: .kubecoder/config.yaml is invalid\n" + detail + "\n"
	if buf.String() != want {
		t.Errorf("rendered:\n%s\nwant:\n%s", buf.String(), want)
	}
}

// A detail-less refusal prints the title alone rather than a blank line after it.
func TestReportWithoutDetailPrintsTheTitleAlone(t *testing.T) {
	var buf bytes.Buffer

	cliproblem.Report(&buf, "rename refused", controllerclient.Problem{
		Document: true, Type: "name-conflict", Title: "that display name is already taken",
	}, 409, nil)

	if got := buf.String(); got != "rename refused: that display name is already taken\n" {
		t.Errorf("rendered %q, want the title line alone", got)
	}
}

// An answer carrying no problem document at all — a 500 with an HTML page — falls back to the
// status code, the only thing there is to say about it. A document-less 503 is deliberately not the
// example: that one never reaches Report, since it classifies as unreachable rather than as a
// refusal.
func TestReportWithoutAProblemDocumentFallsBackToTheStatus(t *testing.T) {
	var buf bytes.Buffer

	cliproblem.Report(&buf, "kc catalog", controllerclient.Problem{}, 500, nil)

	if got := buf.String(); got != "kc catalog: the controller answered 500\n" {
		t.Errorf("rendered %q, want the status fall-back", got)
	}
}

// Line is the same choice for a caller that places the summary itself (`kc status`'s table), and it
// takes the arms in the order that explains the failure: the controller's title first, then the
// decode error, then the status.
func TestLineTakesTheTitleThenTheErrorThenTheStatus(t *testing.T) {
	decodeErr := errors.New("decode environment: unexpected EOF")

	if got := cliproblem.Line("the environment was deleted", 404, nil); got != "the environment was deleted" {
		t.Errorf("Line with a title = %q, want the title verbatim", got)
	}
	if got := cliproblem.Line("the environment was deleted", 404, decodeErr); got != "the environment was deleted" {
		t.Errorf("Line = %q, want the controller's own title to outrank the error", got)
	}
	if got := cliproblem.Line("", 200, decodeErr); got != "the controller's answer could not be read: decode environment: unexpected EOF" {
		t.Errorf("Line with a decode error = %q, want the error that actually occurred", got)
	}
	if got := cliproblem.Line("", 500, nil); got != "the controller answered 500" {
		t.Errorf("Line without a title = %q, want the status fall-back", got)
	}
}

// The status fall-back is gated on a non-2xx AT THE SEAM, so no caller — not even one that passes a
// success status with nothing else — can offer "the controller answered 200" as why a command
// failed.
func TestLineNeverOffersASuccessStatus(t *testing.T) {
	for _, status := range []int{200, 204} {
		if got := cliproblem.Line("", status, nil); strings.Contains(got, "answered") {
			t.Errorf("Line with status %d = %q, want no success status offered as an explanation", status, got)
		}
	}
}

// A body `kc` could not decode is explained by the decode error sitting in the response, never by
// the 200 the body arrived with — a success code says nothing about why the command failed.
func TestReportExplainsAFailedDecodeWithTheDecodeError(t *testing.T) {
	var buf bytes.Buffer

	cliproblem.Report(&buf, "kc catalog", controllerclient.Problem{}, 200,
		errors.New("decode catalog: invalid character 'n' looking for beginning of value"))

	want := "kc catalog: the controller's answer could not be read: " +
		"decode catalog: invalid character 'n' looking for beginning of value\n"
	if buf.String() != want {
		t.Errorf("rendered:\n%s\nwant:\n%s", buf.String(), want)
	}
}

// The at-cap refusal carries no detail at all — its three extension members ARE the message, so
// without them the operator reads a bare title and never learns how many environments the node
// holds. The wording is the one already in service on the bot.
func TestReportRendersTheAtCapCounts(t *testing.T) {
	running, cap_ := 5, 5
	var buf bytes.Buffer

	cliproblem.Report(&buf, "restart refused", controllerclient.Problem{
		Document:            true,
		Type:                "admission-blocked",
		Title:               "node srvk8s4 is at its environment limit",
		Node:                "srvk8s4",
		RunningEnvironments: &running,
		MaxEnvironments:     &cap_,
	}, 409, nil)

	want := "restart refused: node srvk8s4 is at its environment limit\nNode srvk8s4 is at capacity (5/5).\n"
	if buf.String() != want {
		t.Errorf("rendered:\n%s\nwant:\n%s", buf.String(), want)
	}
}

// While environments sit on timer overflow slots (slice 240) the line names how many, in the bot's
// wording — singular for one, plural beyond.
func TestReportNamesTheOverflowInUse(t *testing.T) {
	cases := []struct {
		running, overflow int
		want              string
	}{
		{9, 1, "Node srvk8s4 is at capacity (9/8, 1 on a timer overflow slot).\n"},
		{10, 2, "Node srvk8s4 is at capacity (10/8, 2 on timer overflow slots).\n"},
	}
	for _, c := range cases {
		running, cap_ := c.running, 8
		var buf bytes.Buffer

		cliproblem.Report(&buf, "restart refused", controllerclient.Problem{
			Document:             true,
			Type:                 "admission-blocked",
			Title:                "node srvk8s4 is at its environment limit",
			Node:                 "srvk8s4",
			RunningEnvironments:  &running,
			MaxEnvironments:      &cap_,
			OverflowEnvironments: c.overflow,
		}, 409, nil)

		want := "restart refused: node srvk8s4 is at its environment limit\n" + c.want
		if buf.String() != want {
			t.Errorf("rendered:\n%s\nwant:\n%s", buf.String(), want)
		}
	}
}

// The node's capacity-exempt environments (slice 246) stand outside the slot count and are named
// after it, inside the same parentheses and after any overflow clause; none running, nothing shown.
func TestReportNamesTheExemptEnvironments(t *testing.T) {
	cases := []struct {
		running, cap_, overflow, exempt int
		want                            string
	}{
		{5, 5, 0, 2, "Node srvk8s4 is at capacity (5/5, +2 exempt).\n"},
		{9, 8, 1, 2, "Node srvk8s4 is at capacity (9/8, 1 on a timer overflow slot, +2 exempt).\n"},
		{10, 8, 2, 2, "Node srvk8s4 is at capacity (10/8, 2 on timer overflow slots, +2 exempt).\n"},
		{5, 5, 0, 0, "Node srvk8s4 is at capacity (5/5).\n"},
	}
	for _, c := range cases {
		running, cap_ := c.running, c.cap_
		var buf bytes.Buffer

		cliproblem.Report(&buf, "restart refused", controllerclient.Problem{
			Document:             true,
			Type:                 "admission-blocked",
			Title:                "node srvk8s4 is at its environment limit",
			Node:                 "srvk8s4",
			RunningEnvironments:  &running,
			MaxEnvironments:      &cap_,
			OverflowEnvironments: c.overflow,
			ExemptEnvironments:   c.exempt,
		}, 409, nil)

		want := "restart refused: node srvk8s4 is at its environment limit\n" + c.want
		if buf.String() != want {
			t.Errorf("rendered:\n%s\nwant:\n%s", buf.String(), want)
		}
	}
}

// The OTHER admission-blocked refusal — a node with no configured cap — carries a detail and only
// the `node` member. There are no counts to state, so it renders through its detail alone.
func TestReportOmitsTheCapacityLineWithoutTheCounts(t *testing.T) {
	var buf bytes.Buffer

	cliproblem.Report(&buf, "restart refused", controllerclient.Problem{
		Document: true,
		Type:     "admission-blocked",
		Title:    "node srvk8s4 has no environment limit configured",
		Detail:   "Add controllerConfig.nodes.srvk8s4.maxEnvironments to the chart values and redeploy.",
		Node:     "srvk8s4",
	}, 409, nil)

	want := "restart refused: node srvk8s4 has no environment limit configured\n" +
		"Add controllerConfig.nodes.srvk8s4.maxEnvironments to the chart values and redeploy.\n"
	if buf.String() != want {
		t.Errorf("rendered:\n%s\nwant:\n%s", buf.String(), want)
	}
}

// A request model's refusal carries a generic title and no detail: its reason is the `errors`
// list, one line per failing field, named from the field rather than the request part it sits in.
// A loc that is only the request part — a body that is not JSON at all — keeps it, since there is
// nothing else to name.
func TestReportRendersEachFailingField(t *testing.T) {
	var buf bytes.Buffer

	cliproblem.Report(&buf, "timer create refused", controllerclient.Problem{
		Document: true,
		Type:     "validation-error",
		Title:    "request validation failed",
		Errors: []controllerclient.FieldError{
			{Loc: []any{"body", "at"}, Msg: "Input should have timezone info"},
			{Loc: []any{"body", "tags", float64(1)}, Msg: "Input should be a valid string"},
			{Loc: []any{"body"}, Msg: "JSON decode error"},
		},
	}, 422, nil)

	want := "timer create refused: request validation failed\n" +
		"at: Input should have timezone info\n" +
		"tags.1: Input should be a valid string\n" +
		"body: JSON decode error\n"
	if buf.String() != want {
		t.Errorf("rendered:\n%s\nwant:\n%s", buf.String(), want)
	}
}
