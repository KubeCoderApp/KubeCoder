package exec

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Without Spec.Output the combined output is captured and returned, and a failure's error carries it.
func TestOSRunnerCapturesCombinedOutput(t *testing.T) {
	out, err := OSRunner{}.Run(Spec{Args: []string{"echo out; echo err >&2"}, Shell: true})
	if err != nil {
		t.Fatalf("run: %v", err)
	}
	if out != "out\nerr\n" {
		t.Errorf("output = %q, want both streams captured", out)
	}

	out, err = OSRunner{}.Run(Spec{Args: []string{"echo boom; exit 3"}, Shell: true})
	if err == nil || !strings.Contains(err.Error(), "boom") {
		t.Errorf("err = %v, want a failure carrying the output", err)
	}
	if out != "boom\n" {
		t.Errorf("failed output = %q, want it returned too", out)
	}
}

// With Spec.Output both streams go to the writer as the command writes them — to a file through its
// descriptor — Run returns no output, and a non-zero exit is still an error.
func TestOSRunnerStreamsToOutput(t *testing.T) {
	var buf bytes.Buffer
	out, err := OSRunner{}.Run(Spec{Args: []string{"echo out; echo err >&2"}, Shell: true, Output: &buf})
	if err != nil {
		t.Fatalf("run: %v", err)
	}
	if out != "" || buf.String() != "out\nerr\n" {
		t.Errorf("returned %q, streamed %q; want nothing returned and both streams streamed", out, buf.String())
	}

	f, err := os.Create(filepath.Join(t.TempDir(), "run.log"))
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if _, err := (OSRunner{}).Run(Spec{Args: []string{"echo one; echo two >&2; exit 1"}, Shell: true, Output: f}); err == nil {
		t.Error("a non-zero exit must be an error when streaming too")
	}
	data, err := os.ReadFile(f.Name())
	if err != nil {
		t.Fatal(err)
	}
	if string(data) != "one\ntwo\n" {
		t.Errorf("file holds %q, want both streams", data)
	}
}
