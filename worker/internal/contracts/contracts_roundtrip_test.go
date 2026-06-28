// Round-trip wire-fidelity test for the generated worker contracts package.
//
// For every worker contract model type, the committed golden fixture under testdata/
// (emitter-produced, fully-populated, sorted-key + compact) is unmarshalled into the
// generated Go type, re-marshalled, and asserted byte-equal to the fixture. This proves
// the Go side reproduces surface ③ wire bytes exactly — tags, pointer/value mapping,
// datetime formatting, and verbatim enum slugs (in-progress, login_required, the
// ProblemType kebab slugs, the GithubLevel slugs). encoding/json marshals struct fields
// alphabetically, which the sorted-key fixtures match.
package contracts

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// roundTrip unmarshals the fixture bytes into a fresh T, re-marshals, and returns the
// produced bytes. Marshal omits the fixtures' trailing newline, so the caller compares
// against the trimmed fixture.
func roundTrip[T any](t *testing.T, data []byte) []byte {
	t.Helper()
	var v T
	if err := json.Unmarshal(data, &v); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	out, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	return out
}

// cases pairs each fixture file (by wire name) with a round-trip closure over its
// generated type. Every worker contract MODEL type is covered.
var cases = map[string]func(t *testing.T, data []byte) []byte{
	"ReadyStep":        roundTrip[ReadyStep],
	"ReadyzReport":     roundTrip[ReadyzReport],
	"ClaudeCodeStatus": roundTrip[ClaudeCodeStatus],
	"TunnelStatus":     roundTrip[TunnelStatus],
	"WorkerStatus":     roundTrip[WorkerStatus],
	"WorkerGithub":     roundTrip[WorkerGithub],
	"WorkerCodeTunnel": roundTrip[WorkerCodeTunnel],
	"WorkerClaudeCode": roundTrip[WorkerClaudeCode],
	"WorkerPreamble":   roundTrip[WorkerPreamble],
	"WorkerEnvConfig":  roundTrip[WorkerEnvConfig],
	"Problem":          roundTrip[Problem],

	"SessionEntry":        roundTrip[SessionEntry],
	"RuntimeState":        roundTrip[RuntimeState],
	"SessionView":         roundTrip[SessionView],
	"SessionListResponse": roundTrip[SessionListResponse],
	"SessionOpResult":     roundTrip[SessionOpResult],
	"SessionCwdsResponse": roundTrip[SessionCwdsResponse],
	"SessionStartRequest": roundTrip[SessionStartRequest],

	"AgentNotificationForward": roundTrip[AgentNotificationForward],
	"SetupStatus":              roundTrip[SetupStatus],
	"SetupStep":                roundTrip[SetupStep],
}

func TestRoundTrip(t *testing.T) {
	entries, err := os.ReadDir("testdata")
	if err != nil {
		t.Fatalf("read testdata: %v", err)
	}

	// Guard: every fixture file has a matching case, and every case has a fixture — so a
	// new model's fixture cannot be silently skipped, and a stale case cannot pass vacuously.
	seen := map[string]bool{}
	for _, entry := range entries {
		name := entry.Name()
		if filepath.Ext(name) != ".json" {
			continue
		}
		wireName := name[:len(name)-len(".json")]
		seen[wireName] = true
		if _, ok := cases[wireName]; !ok {
			t.Errorf("fixture %s has no round-trip case", name)
		}
	}
	for wireName := range cases {
		if !seen[wireName] {
			t.Errorf("case %s has no testdata fixture", wireName)
		}
	}

	for wireName, fn := range cases {
		t.Run(wireName, func(t *testing.T) {
			raw, err := os.ReadFile(filepath.Join("testdata", wireName+".json"))
			if err != nil {
				t.Fatalf("read fixture: %v", err)
			}
			// Fixtures carry a trailing newline; Marshal does not emit one.
			want := raw
			if n := len(want); n > 0 && want[n-1] == '\n' {
				want = want[:n-1]
			}

			got := fn(t, raw)
			if string(got) != string(want) {
				t.Errorf("round-trip not byte-equal:\n in=%s\nout=%s", want, got)
			}
		})
	}
}
