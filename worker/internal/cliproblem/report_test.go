package cliproblem_test

import (
	"bytes"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/cliproblem"
)

// The controller's own words are what the user reads: its title on the lead line, its detail whole on
// its own line(s) — a multi-line composition error included.
func TestReportRendersTitleAndDetail(t *testing.T) {
	const detail = "services.postgres: unknown catalog entry 'postgres17'\nports[1].type: 'grpc' is not one of http|https|tcp|udp|tcp/udp"
	var buf bytes.Buffer

	cliproblem.Report(&buf, "restart refused", ".kubecoder/config.yaml is invalid", detail, 422)

	want := "restart refused: .kubecoder/config.yaml is invalid\n" + detail + "\n"
	if buf.String() != want {
		t.Errorf("rendered:\n%s\nwant:\n%s", buf.String(), want)
	}
}

// A detail-less refusal prints the title alone rather than a blank line after it.
func TestReportWithoutDetailPrintsTheTitleAlone(t *testing.T) {
	var buf bytes.Buffer

	cliproblem.Report(&buf, "rename refused", "that display name is already taken", "", 409)

	if got := buf.String(); got != "rename refused: that display name is already taken\n" {
		t.Errorf("rendered %q, want the title line alone", got)
	}
}

// An answer carrying no problem document at all (a proxy's bare 503) falls back to the status code —
// the only thing there is to say about such an answer.
func TestReportWithoutAProblemDocumentFallsBackToTheStatus(t *testing.T) {
	var buf bytes.Buffer

	cliproblem.Report(&buf, "kc catalog", "", "", 503)

	if got := buf.String(); got != "kc catalog: the controller answered 503\n" {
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
