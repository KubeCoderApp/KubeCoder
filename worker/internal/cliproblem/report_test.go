package cliproblem_test

import (
	"bytes"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/cliproblem"
	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

// The controller's own words are what the user reads: its title on the lead line, its detail whole on
// its own line(s) — a multi-line composition error included.
func TestReportRendersTitleAndDetail(t *testing.T) {
	const detail = "services.postgres: unknown catalog entry 'postgres17'\nports[1].type: 'grpc' is not one of http|https|tcp|udp|tcp/udp"
	var buf bytes.Buffer

	cliproblem.Report(&buf, "restart refused", controllerclient.Problem{
		Document: true, Type: "validation-error", Title: ".kubecoder/config.yaml is invalid", Detail: detail,
	}, 422)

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
	}, 409)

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

	cliproblem.Report(&buf, "kc catalog", controllerclient.Problem{}, 500)

	if got := buf.String(); got != "kc catalog: the controller answered 500\n" {
		t.Errorf("rendered %q, want the status fall-back", got)
	}
}

// Line is the same two-arm choice for a caller that places the summary itself (`kc status`'s table).
func TestLineIsTheTitleOrTheStatus(t *testing.T) {
	if got := cliproblem.Line("the environment was deleted", 404); got != "the environment was deleted" {
		t.Errorf("Line with a title = %q, want the title verbatim", got)
	}
	if got := cliproblem.Line("", 500); got != "the controller answered 500" {
		t.Errorf("Line without a title = %q, want the status fall-back", got)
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
	}, 409)

	want := "restart refused: node srvk8s4 is at its environment limit\nNode srvk8s4 is at capacity (5/5).\n"
	if buf.String() != want {
		t.Errorf("rendered:\n%s\nwant:\n%s", buf.String(), want)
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
	}, 409)

	want := "restart refused: node srvk8s4 has no environment limit configured\n" +
		"Add controllerConfig.nodes.srvk8s4.maxEnvironments to the chart values and redeploy.\n"
	if buf.String() != want {
		t.Errorf("rendered:\n%s\nwant:\n%s", buf.String(), want)
	}
}
