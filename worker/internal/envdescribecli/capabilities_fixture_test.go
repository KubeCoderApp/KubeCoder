package envdescribecli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// The worker half of the capabilities drift gate (#691). Its Python twin,
// packages/kubecoder-contracts/tests/test_capabilities_fixture.py, pins the fixture's leaf set to the
// pydantic Capabilities model and reads nothing under `describe`; this file is the only reader that
// proves those dispositions true of the running command. A capability added to the contract therefore
// reds on the Python side until the fixture states it, and reds here until `kc env describe` carries
// it — which is the silent-disappearance path #691 names.
//
// The mirror is hand-written in THREE places and this gate reaches all three, because it drives the
// whole in-worker chain from wire JSON: the tolerant decode structs
// (controllerclient.Capabilities), the capabilitiesView projection, and the hand-written human text
// block. A field missing from the decode arrives as a zero value and fails the sample comparison; a
// field missing from either render fails its coverage check.
//
// Three leaves are omitted from the self-read yet still shown, because `kc env describe` reads them
// off the pod's own mounted env file instead. Their fixture entries carry a `composeTime` block, and
// this gate serves the env file a DIFFERENT value than the wire — so the render carrying the env
// file's value is what proves the source moved, and the render slot stays claimed against the
// reverse coverage direction.

// capabilityLeaf is one entry of the shared fixture's `leaves` array: the dotted camelCase wire path
// inside the `capabilities` object, a wire-valid sample for it, and what `kc env describe` does with
// it — `describe` for a rendered leaf, `reason` for a deliberately omitted one, plus `composeTime`
// on an omitted leaf whose fact the command reads off the mounted env file instead.
type capabilityLeaf struct {
	WirePath    string                 `json:"wirePath"`
	Sample      json.RawMessage        `json:"sample"`
	Disposition string                 `json:"disposition"`
	Reason      string                 `json:"reason"`
	Describe    *capabilityRender      `json:"describe"`
	ComposeTime *capabilityComposeTime `json:"composeTime"`
}

// capabilityComposeTime is carried by an omitted leaf whose FACT `kc env describe` still shows,
// sourced from the pod's own mounted env file. EnvFileSample is the value that file supplies here —
// pinned different from the leaf's wire sample, so a render carrying it can only have come from the
// env file — and Describe is the render slot the fact occupies, claimed so a slot no leaf accounts
// for still reds.
type capabilityComposeTime struct {
	EnvFileSample json.RawMessage   `json:"envFileSample"`
	Describe      *capabilityRender `json:"describe"`
}

// capabilityRender says where a value lands in each form: JSON is a dotted path under the
// `--output=json` `capabilities` object (the projection reshapes `github.level` to a bare `github`
// and `samba.enabled` to a bare `samba`); TextLabel is the human `capabilities:` line that carries
// it and TextFragment the substring that line must contain, which is not the value itself where the
// render words it (`true` renders `enabled`).
type capabilityRender struct {
	JSON         string `json:"json"`
	TextLabel    string `json:"textLabel"`
	TextFragment string `json:"textFragment"`
}

const (
	dispositionRendered = "rendered"
	dispositionOmitted  = "omitted"
)

// loadCapabilityLeaves reads the shared fixture (the single source this gate and the pydantic-side
// test both read; consumed read-only). Path is relative to the envdescribecli pkg dir:
// worker/internal/envdescribecli -> repo root's contracts_fixtures/.
//
// Anti-vacuity: an unreadable, undecodable, empty or structurally incomplete fixture is fatal, and so
// is one carrying only one disposition — an all-omitted fixture would make the coverage check pass
// having proven nothing.
func loadCapabilityLeaves(t *testing.T) []capabilityLeaf {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts_fixtures", "environment_capabilities.json"))
	if err != nil {
		t.Fatalf("read capabilities fixture: %v", err)
	}
	var fixture struct {
		Leaves []capabilityLeaf `json:"leaves"`
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatalf("decode capabilities fixture: %v", err)
	}
	if len(fixture.Leaves) == 0 {
		t.Fatalf("capabilities fixture is empty")
	}

	rendered, omitted := 0, 0
	for _, leaf := range fixture.Leaves {
		if leaf.WirePath == "" || len(leaf.Sample) == 0 {
			t.Fatalf("capabilities fixture leaf %+v has no wirePath or no sample", leaf)
		}
		switch leaf.Disposition {
		case dispositionRendered:
			if leaf.Describe == nil || leaf.Describe.JSON == "" || leaf.Describe.TextLabel == "" || leaf.Describe.TextFragment == "" {
				t.Fatalf("rendered leaf %q must carry describe.json, describe.textLabel and describe.textFragment", leaf.WirePath)
			}
			rendered++
		case dispositionOmitted:
			if leaf.Reason == "" {
				t.Fatalf("omitted leaf %q must carry a reason", leaf.WirePath)
			}
			if ct := leaf.ComposeTime; ct != nil {
				if len(ct.EnvFileSample) == 0 || ct.Describe == nil || ct.Describe.JSON == "" ||
					ct.Describe.TextLabel == "" || ct.Describe.TextFragment == "" {
					t.Fatalf("compose-time leaf %q must carry composeTime.envFileSample and a complete composeTime.describe", leaf.WirePath)
				}
				// Anti-vacuity: same value on both sources and the render proves nothing about which
				// one it came from.
				if decodeJSON(t, ct.EnvFileSample) == decodeJSON(t, leaf.Sample) {
					t.Fatalf("compose-time leaf %q: envFileSample equals the wire sample, so the render cannot tell the two sources apart", leaf.WirePath)
				}
			}
			omitted++
		default:
			t.Fatalf("leaf %q has unknown disposition %q", leaf.WirePath, leaf.Disposition)
		}
	}
	if rendered == 0 || omitted == 0 {
		t.Fatalf("fixture must carry both dispositions; got %d rendered / %d omitted", rendered, omitted)
	}
	return fixture.Leaves
}

// decodeJSON decodes a fixture sample to its comparable Go value (fatal on malformed JSON).
func decodeJSON(t *testing.T, raw json.RawMessage) any {
	t.Helper()
	var v any
	if err := json.Unmarshal(raw, &v); err != nil {
		t.Fatalf("decode fixture sample %s: %v", raw, err)
	}
	return v
}

// assembleCapabilities nests every leaf's sample back into one complete wire capabilities document —
// omitted leaves included, which is what makes the omission checks below assertions about the render
// rather than about the payload.
func assembleCapabilities(t *testing.T, leaves []capabilityLeaf) map[string]any {
	t.Helper()
	caps := map[string]any{}
	for _, leaf := range leaves {
		var sample any
		if err := json.Unmarshal(leaf.Sample, &sample); err != nil {
			t.Fatalf("decode sample for %q: %v", leaf.WirePath, err)
		}
		setWirePath(caps, leaf.WirePath, sample)
	}
	return caps
}

// setWirePath nests value into dst at a dotted wire path, creating the intermediate objects.
func setWirePath(dst map[string]any, path string, value any) {
	segments := strings.Split(path, ".")
	cur := dst
	for _, seg := range segments[:len(segments)-1] {
		next, ok := cur[seg].(map[string]any)
		if !ok {
			next = map[string]any{}
			cur[seg] = next
		}
		cur = next
	}
	cur[segments[len(segments)-1]] = value
}

// describeFixtureCapabilities runs `kc env describe` in both forms over the assembled document,
// through the real HTTP self-read so the tolerant decode is part of the chain under test, and returns
// the projected `capabilities` object plus the human `capabilities:` block as label -> rendered value.
func describeFixtureCapabilities(t *testing.T, leaves []capabilityLeaf) (map[string]any, map[string]string) {
	t.Helper()
	payload, err := json.Marshal(map[string]any{
		"envId":        "env-abc",
		"name":         "my-env",
		"status":       "running",
		"mode":         "normal",
		"issues":       []any{},
		"services":     []any{},
		"ports":        []any{},
		"endpoints":    map[string]any{"host": "my-env.home", "dnsName": "my-env.home"},
		"capabilities": assembleCapabilities(t, leaves),
		"memoryLimit":  "8Gi",
	})
	if err != nil {
		t.Fatalf("encode self-read payload: %v", err)
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(payload)
	}))
	defer srv.Close()

	run := func(jsonOutput bool) string {
		d, out, errb := fixtureDeps(t, srv.URL, leaves)
		if code := Run(d, jsonOutput); code != 0 {
			t.Fatalf("kc env describe (json=%v) exit = %d, want 0; stderr:\n%s", jsonOutput, code, errb.String())
		}
		return out.String()
	}

	var view struct {
		Capabilities map[string]any `json:"capabilities"`
	}
	if err := json.Unmarshal([]byte(run(true)), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v", err)
	}
	if len(view.Capabilities) == 0 {
		t.Fatalf("--output=json carries no capabilities object")
	}
	return view.Capabilities, capabilitiesBlock(t, run(false))
}

// capabilitiesBlock parses the human rundown's `capabilities:` section — the lines from its heading up
// to the blank line that closes it — into label -> value. Cutting on the first colon keeps a value's
// own scheme separator (`https://…`) inside the value.
func capabilitiesBlock(t *testing.T, rundown string) map[string]string {
	t.Helper()
	lines := strings.Split(rundown, "\n")
	start := -1
	for i, line := range lines {
		if strings.TrimSpace(line) == "capabilities:" {
			start = i + 1
			break
		}
	}
	if start < 0 {
		t.Fatalf("human rundown has no capabilities: block; got:\n%s", rundown)
	}
	block := map[string]string{}
	for _, line := range lines[start:] {
		if strings.TrimSpace(line) == "" {
			break
		}
		label, value, ok := strings.Cut(line, ":")
		if !ok {
			t.Fatalf("capabilities line %q has no label; got:\n%s", line, rundown)
		}
		block[strings.TrimSpace(label)] = strings.TrimSpace(value)
	}
	if len(block) == 0 {
		t.Fatalf("human capabilities: block is empty; got:\n%s", rundown)
	}
	return block
}

// fixtureDeps wires the real self-read client against the fixture server, so Run exercises decode ->
// projection -> render rather than starting from Go structs the way describe_test.go's fake does. The
// compose-time half is the fixture's too: every composeTime leaf's envFileSample lands on the Deps
// field that stands in for the pod's mounted env file.
func fixtureDeps(t *testing.T, baseURL string, leaves []capabilityLeaf) (Deps, *strings.Builder, *strings.Builder) {
	t.Helper()
	var out, errb strings.Builder
	d := Deps{
		EnvId:  "env-abc",
		Client: controllerclient.New(baseURL, "env-token"),
		Out:    &out,
		Err:    &errb,
	}
	for _, leaf := range leaves {
		if leaf.ComposeTime != nil {
			applyEnvFileSample(t, &d, leaf)
		}
	}
	return d, &out, &errb
}

// applyEnvFileSample fills the Deps field a compose-time leaf's fact is read into. The wire path ->
// field mapping is the one thing this gate cannot derive — Deps names its compose-time fields in Go,
// not on the wire — so an unwired path is fatal rather than silently compared against a zero value.
func applyEnvFileSample(t *testing.T, d *Deps, leaf capabilityLeaf) {
	t.Helper()
	var target any
	switch leaf.WirePath {
	case "github.level":
		target = &d.Github
	case "fleetAdmin.enabled":
		target = &d.FleetAdmin
	case "samba.enabled":
		target = &d.Samba
	default:
		t.Fatalf("compose-time leaf %q names no Deps field; wire it in applyEnvFileSample", leaf.WirePath)
	}
	if err := json.Unmarshal(leaf.ComposeTime.EnvFileSample, target); err != nil {
		t.Fatalf("decode envFileSample for %q: %v", leaf.WirePath, err)
	}
}

// renderCoverageProblems compares the fixture against both forms in BOTH directions: every leaf that
// claims a render slot must reach its declared JSON path carrying the value its SOURCE supplies —
// the wire sample for a rendered leaf, the env file's for a compose-time one — and its declared text
// line carrying its fragment; and no path or label may appear in the render that no leaf claims. The
// second direction is what makes the omission checks binding — a leaf dropped from the fixture cannot
// hide behind a render that still carries it. For a compose-time leaf the first direction is also the
// re-sourcing gate: the two samples differ, so the wire value reaching the render reds here.
func renderCoverageProblems(caps map[string]any, block map[string]string, leaves []capabilityLeaf) []string {
	var problems []string
	claimedPaths := map[string]bool{}
	claimedLabels := map[string]bool{}

	for _, leaf := range leaves {
		render, sample := leaf.Describe, leaf.Sample
		if leaf.Disposition != dispositionRendered {
			if leaf.ComposeTime == nil {
				continue
			}
			render, sample = leaf.ComposeTime.Describe, leaf.ComposeTime.EnvFileSample
		}
		claimedPaths[render.JSON] = true
		claimedLabels[render.TextLabel] = true

		var want any
		if err := json.Unmarshal(sample, &want); err != nil {
			problems = append(problems, fmt.Sprintf("%s: sample is not valid JSON: %v", leaf.WirePath, err))
			continue
		}
		got, ok := lookupJSONPath(caps, render.JSON)
		switch {
		case !ok:
			problems = append(problems, fmt.Sprintf("%s: --output=json has no capabilities.%s", leaf.WirePath, render.JSON))
		case !reflect.DeepEqual(got, want):
			problems = append(problems, fmt.Sprintf("%s: capabilities.%s = %v, want the fixture sample %v", leaf.WirePath, render.JSON, got, want))
		}

		line, ok := block[render.TextLabel]
		switch {
		case !ok:
			problems = append(problems, fmt.Sprintf("%s: human capabilities: block has no %q line", leaf.WirePath, render.TextLabel))
		case !strings.Contains(line, render.TextFragment):
			problems = append(problems, fmt.Sprintf("%s: human %q line = %q, missing %q", leaf.WirePath, render.TextLabel, line, render.TextFragment))
		}
	}

	for _, path := range jsonLeafPaths(caps, "") {
		if !claimedPaths[path] {
			problems = append(problems, fmt.Sprintf("--output=json renders capabilities.%s, which no fixture leaf claims", path))
		}
	}
	for label := range block {
		if !claimedLabels[label] {
			problems = append(problems, fmt.Sprintf("human capabilities: block renders a %q line, which no fixture leaf claims", label))
		}
	}
	sort.Strings(problems)
	return problems
}

// omissionProblems holds the deliberate omissions to their record: a leaf the fixture marks omitted
// must not appear at its wire path in the projection. Rendering one is a decision that updates the
// fixture, not a drift. A compose-time leaf is omitted too — its own wire path stays out; what the
// projection carries at the reshaped path beside it is the env file's value, checked above.
func omissionProblems(caps map[string]any, leaves []capabilityLeaf) []string {
	var problems []string
	for _, leaf := range leaves {
		if leaf.Disposition != dispositionOmitted {
			continue
		}
		if _, ok := lookupJSONPath(caps, leaf.WirePath); ok {
			problems = append(problems, fmt.Sprintf("%s is marked omitted (%s) but --output=json renders it", leaf.WirePath, leaf.Reason))
		}
	}
	sort.Strings(problems)
	return problems
}

// jsonLeafPaths returns the dotted path of every non-object value in v.
func jsonLeafPaths(v any, prefix string) []string {
	m, ok := v.(map[string]any)
	if !ok || len(m) == 0 {
		return []string{prefix}
	}
	var paths []string
	for key, sub := range m {
		path := key
		if prefix != "" {
			path = prefix + "." + key
		}
		paths = append(paths, jsonLeafPaths(sub, path)...)
	}
	return paths
}

func lookupJSONPath(v any, path string) (any, bool) {
	cur := v
	for _, seg := range strings.Split(path, ".") {
		m, ok := cur.(map[string]any)
		if !ok {
			return nil, false
		}
		cur, ok = m[seg]
		if !ok {
			return nil, false
		}
	}
	return cur, true
}

// Every capability the Environment contract carries is accounted for by `kc env describe`: each
// rendered leaf survives decode, projection and BOTH renders carrying its own value, each deliberate
// omission stays out, and neither form renders anything the fixture does not claim.
func TestDescribeCoversEveryCapabilityTheContractCarries(t *testing.T) {
	leaves := loadCapabilityLeaves(t)
	caps, block := describeFixtureCapabilities(t, leaves)

	if problems := renderCoverageProblems(caps, block, leaves); len(problems) > 0 {
		t.Errorf("kc env describe drifted from the capabilities fixture:\n  %s", strings.Join(problems, "\n  "))
	}
	if problems := omissionProblems(caps, leaves); len(problems) > 0 {
		t.Errorf("a deliberate capability omission is no longer omitted:\n  %s", strings.Join(problems, "\n  "))
	}
}

// The comparison itself reds on drift in every direction it is meant to catch — the check passing
// above is a statement about the code, not about the checker.
func TestCapabilityCoverageRedsOnDrift(t *testing.T) {
	leaves := loadCapabilityLeaves(t)
	caps, block := describeFixtureCapabilities(t, leaves)

	// A capability added to the contract and forgotten in the worker: the fixture states it, the
	// render does not carry it. This is #691's failure, verbatim.
	added := append(append([]capabilityLeaf{}, leaves...), capabilityLeaf{
		WirePath:    "driftProbe.enabled",
		Sample:      json.RawMessage(`true`),
		Disposition: dispositionRendered,
		Describe:    &capabilityRender{JSON: "driftProbe", TextLabel: "drift-probe", TextFragment: "enabled"},
	})
	if problems := renderCoverageProblems(caps, block, added); len(problems) == 0 {
		t.Errorf("a fixture leaf the render does not carry must red")
	}

	// The other direction: the render carries a capability no fixture leaf claims.
	dropped := []capabilityLeaf{}
	skipped := false
	for _, leaf := range leaves {
		if leaf.Disposition == dispositionRendered && !skipped {
			skipped = true
			continue
		}
		dropped = append(dropped, leaf)
	}
	if problems := renderCoverageProblems(caps, block, dropped); len(problems) == 0 {
		t.Errorf("a rendered capability no fixture leaf claims must red")
	}

	// A deliberate omission that started rendering — every omitted leaf in turn, taken from the
	// fixture rather than named here so the check outlives any one omission.
	for _, leaf := range leaves {
		if leaf.Disposition != dispositionOmitted {
			continue
		}
		if problems := omissionProblems(graftAt(t, caps, leaf.WirePath, leaf.Sample), leaves); len(problems) == 0 {
			t.Errorf("omitted capability %s must red once it starts rendering", leaf.WirePath)
		}
	}

	// A compose-time fact that went back to the self-read: the render slot carries the WIRE sample
	// instead of the env file's. This is the re-sourcing itself under gate — the drift a rendered
	// leaf's own check cannot see, because both sources fill the same slot.
	for _, leaf := range leaves {
		if leaf.ComposeTime == nil {
			continue
		}
		resourced := graftAt(t, caps, leaf.ComposeTime.Describe.JSON, leaf.Sample)
		if problems := renderCoverageProblems(resourced, block, leaves); len(problems) == 0 {
			t.Errorf("compose-time capability %s must red once the self-read's value reaches the render", leaf.WirePath)
		}
	}
}

// graftAt returns the projected capabilities with sample grafted in at path — a render carrying a
// value it must not. The copy round-trips through JSON so grafting into a nested object cannot reach
// back into caps.
func graftAt(t *testing.T, caps map[string]any, path string, sample json.RawMessage) map[string]any {
	t.Helper()
	raw, err := json.Marshal(caps)
	if err != nil {
		t.Fatalf("re-encode projected capabilities: %v", err)
	}
	var grafted map[string]any
	if err := json.Unmarshal(raw, &grafted); err != nil {
		t.Fatalf("re-decode projected capabilities: %v", err)
	}
	setWirePath(grafted, path, decodeJSON(t, sample))
	return grafted
}

// A value change is not drift: the gate compares each leaf against the fixture's own sample, so an env
// whose capabilities carry different values still passes — only the field SET is pinned here. Driving
// it through the compose-time leaf pins the other half too: the env file's value reaches the render
// from the fixture, so a hard-coded grant in fixtureDeps would red.
func TestCapabilityGateComparesSamplesNotHardCodedValues(t *testing.T) {
	leaves := loadCapabilityLeaves(t)
	for i := range leaves {
		if leaves[i].WirePath == "github.level" {
			leaves[i].ComposeTime = &capabilityComposeTime{
				EnvFileSample: json.RawMessage(`"ro"`),
				Describe:      &capabilityRender{JSON: "github", TextLabel: "github", TextFragment: "ro"},
			}
		}
	}
	caps, block := describeFixtureCapabilities(t, leaves)
	if problems := renderCoverageProblems(caps, block, leaves); len(problems) > 0 {
		t.Errorf("a different sample value must still pass:\n  %s", strings.Join(problems, "\n  "))
	}
}
