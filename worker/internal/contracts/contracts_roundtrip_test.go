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
	"strings"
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
	"ReadyStep":          roundTrip[ReadyStep],
	"ReadyzReport":       roundTrip[ReadyzReport],
	"TunnelStatus":       roundTrip[TunnelStatus],
	"EnvActivity":        roundTrip[EnvActivity],
	"EditorStatus":       roundTrip[EditorStatus],
	"EditorToken":        roundTrip[EditorToken],
	"HeldCertificate":    roundTrip[HeldCertificate],
	"HttpsCertificate":   roundTrip[HttpsCertificate],
	"HttpsStatus":        roundTrip[HttpsStatus],
	"WorkerStatus":       roundTrip[WorkerStatus],
	"WorkerGithub":       roundTrip[WorkerGithub],
	"WorkerCodeTunnel":   roundTrip[WorkerCodeTunnel],
	"WorkerSshd":         roundTrip[WorkerSshd],
	"WorkerHttpsPort":    roundTrip[WorkerHttpsPort],
	"SshdStatus":         roundTrip[SshdStatus],
	"SshdHostIdentity":   roundTrip[SshdHostIdentity],
	"WorkerPreamble":     roundTrip[WorkerPreamble],
	"InstructionSection": roundTrip[InstructionSection],
	"WorkerKubeconfig":   roundTrip[WorkerKubeconfig],
	"Port":               roundTrip[Port],
	"ExposedPort":        roundTrip[ExposedPort],
	"WorkerService":      roundTrip[WorkerService],
	"WorkerEnvConfig":    roundTrip[WorkerEnvConfig],
	"Problem":            roundTrip[Problem],

	"NudgeExclusion":      roundTrip[NudgeExclusion],
	"SessionEntry":        roundTrip[SessionEntry],
	"RuntimeState":        roundTrip[RuntimeState],
	"SessionView":         roundTrip[SessionView],
	"SessionListResponse": roundTrip[SessionListResponse],
	"SessionOpResult":     roundTrip[SessionOpResult],
	"SessionCwdsResponse": roundTrip[SessionCwdsResponse],
	"SessionStartRequest": roundTrip[SessionStartRequest],

	"StatusSnapshot":        roundTrip[StatusSnapshot],
	"HeadlessCreateRequest": roundTrip[HeadlessCreateRequest],
	"HeadlessSendRequest":   roundTrip[HeadlessSendRequest],
	"LogEvent":              roundTrip[LogEvent],
	"MessageEvent":          roundTrip[MessageEvent],
	"ResultEvent":           roundTrip[ResultEvent],
	"SessionLogResponse":    roundTrip[SessionLogResponse],

	"AgentNotificationForward": roundTrip[AgentNotificationForward],
	"SetupStatus":              roundTrip[SetupStatus],
	"SetupStep":                roundTrip[SetupStep],

	"ProjectCommandRequest": roundTrip[ProjectCommandRequest],
	"ProjectCommandResult":  roundTrip[ProjectCommandResult],
}

// TestRoundTrip round-trips the fully-populated golden fixtures under testdata/. The existing
// guard cleanly ignores the testdata/minimal/ subdir (a directory has no .json extension), so the
// minimal pass below is purely additive.
func TestRoundTrip(t *testing.T) {
	runFixtureDir(t, "testdata")
}

// TestRoundTripMinimal round-trips the required-fields-only (absent-optional) projection of every
// worker contract model under testdata/minimal/ through the SAME `cases` closures. It proves the Go
// side reproduces the minimal wire bytes exactly — a dropped `omitempty` or a pointer↔value
// regression on an optional field surfaces here as a byte-inequality, independent of the
// fully-populated pass above.
func TestRoundTripMinimal(t *testing.T) {
	runFixtureDir(t, filepath.Join("testdata", "minimal"))
}

// runFixtureDir round-trips every *.json fixture in dir through its matching `cases` closure and
// asserts byte-equality against the trimmed fixture, guarding both directions: every fixture has a
// case (a new model's fixture cannot be silently skipped) and every case has a fixture (a stale
// case cannot pass vacuously). Shared by both round-trip passes over the same `cases` map.
func runFixtureDir(t *testing.T, dir string) {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatalf("read %s: %v", dir, err)
	}

	seen := map[string]bool{}
	for _, entry := range entries {
		name := entry.Name()
		if filepath.Ext(name) != ".json" {
			continue
		}
		wireName := name[:len(name)-len(".json")]
		seen[wireName] = true
		if _, ok := cases[wireName]; !ok {
			t.Errorf("fixture %s has no round-trip case", filepath.Join(dir, name))
		}
	}
	for wireName := range cases {
		if !seen[wireName] {
			t.Errorf("case %s has no fixture under %s", wireName, dir)
		}
	}

	for wireName, fn := range cases {
		t.Run(wireName, func(t *testing.T) {
			raw, err := os.ReadFile(filepath.Join(dir, wireName+".json"))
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

// TestOptionalKeysAbsent is the authoritative, self-contained proof that the generated ,omitempty
// tags drop absent optionals: a TunnelStatus with only its required `state` set and all four
// optional pointer fields nil must marshal to bytes carrying `state` and NONE of the optional keys.
// This holds independent of whole-fixture byte-equality.
func TestOptionalKeysAbsent(t *testing.T) {
	out, err := json.Marshal(TunnelStatus{State: TunnelStateInactive})
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	got := string(out)
	if !strings.Contains(got, `"state"`) {
		t.Errorf("marshalled TunnelStatus %s missing required key \"state\"", got)
	}
	for _, key := range []string{`"url"`, `"userCode"`, `"expiresAt"`, `"verificationUri"`} {
		if strings.Contains(got, key) {
			t.Errorf("marshalled TunnelStatus %s must omit absent optional key %s", got, key)
		}
	}
}
