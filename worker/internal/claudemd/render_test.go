package claudemd

import (
	"flag"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// update, when set via `go test -update`, rewrites the golden files from the current
// render instead of comparing against them. Never hand-edit a golden — regenerate it.
var update = flag.Bool("update", false, "rewrite golden files instead of comparing")

func render(t *testing.T, ctx Context) string {
	t.Helper()
	out, err := Render(ctx)
	if err != nil {
		t.Fatalf("Render: %v", err)
	}
	return out
}

func baseCtx() Context {
	return Context{
		EnvId:       "pvginkel-designassistant-a3efb1",
		Cwd:         "DesignAssistant",
		GithubLevel: "rw",
	}
}

func TestRendersEnvIdAndCwd(t *testing.T) {
	out := render(t, baseCtx())
	if !strings.Contains(out, "pvginkel-designassistant-a3efb1") {
		t.Errorf("env id missing")
	}
	if !strings.Contains(out, "/work/DesignAssistant") {
		t.Errorf("/work/cwd missing")
	}
}

func TestGithubLevelConditionals(t *testing.T) {
	rw := baseCtx()
	rw.GithubLevel = "rw"
	rwOut := render(t, rw)
	if !strings.Contains(rwOut, "**read-write** GitHub access") {
		t.Errorf("rw block missing")
	}
	if strings.Contains(rwOut, "no** GitHub") {
		t.Errorf("rw should not contain none-block prose")
	}
	none := baseCtx()
	none.GithubLevel = "none"
	out := render(t, none)
	if !strings.Contains(out, "no** GitHub") {
		t.Errorf("none block missing")
	}
	if strings.Contains(out, "**read-write** GitHub access") {
		t.Errorf("none should not contain rw-block prose")
	}
}

// TestInstructionsRegion covers the "what this environment can do" region: the env-level
// instructions lead paragraph, the per-service/tool subsections (name heading + body), the
// empty-body omission, list ordering, and verbatim (non-templated) body insertion.
func TestInstructionsRegion(t *testing.T) {
	const regionHeader = "## What this environment can do"

	// Env-level instructions render as the region's lead paragraph.
	withEnv := baseCtx()
	withEnv.Instructions = "This env runs the DesignAssistant web app plus its Postgres database."
	env := render(t, withEnv)
	if !strings.Contains(env, regionHeader) {
		t.Errorf("region header missing when env instructions set")
	}
	if !strings.Contains(env, "This env runs the DesignAssistant web app plus its Postgres database.") {
		t.Errorf("env-level instructions body missing")
	}

	// No instructions anywhere -> the whole region is absent.
	if out := render(t, baseCtx()); strings.Contains(out, regionHeader) {
		t.Errorf("region header should be absent when there are no instructions")
	}

	// A per-service/tool section renders its name as a heading and its instructions as the body,
	// with multiple sections in list order.
	withSections := baseCtx()
	withSections.InstructionSections = []InstructionSection{
		{Name: "web", Instructions: "The web app serves on http://localhost:5000."},
		{Name: "postgres", Instructions: "Postgres listens on :5432."},
	}
	sec := render(t, withSections)
	if !strings.Contains(sec, regionHeader) {
		t.Errorf("region header missing when only sections set")
	}
	if !strings.Contains(sec, "### web") || !strings.Contains(sec, "The web app serves on http://localhost:5000.") {
		t.Errorf("web section heading/body missing")
	}
	if !strings.Contains(sec, "### postgres") || !strings.Contains(sec, "Postgres listens on :5432.") {
		t.Errorf("postgres section heading/body missing")
	}
	if strings.Index(sec, "### web") > strings.Index(sec, "### postgres") {
		t.Errorf("sections rendered out of order: web must precede postgres")
	}

	// A section with an empty body renders nothing (not even its heading).
	withEmpty := baseCtx()
	withEmpty.InstructionSections = []InstructionSection{
		{Name: "kept", Instructions: "Rendered."},
		{Name: "dropped", Instructions: ""},
	}
	empty := render(t, withEmpty)
	if !strings.Contains(empty, "### kept") {
		t.Errorf("non-empty section missing")
	}
	if strings.Contains(empty, "### dropped") {
		t.Errorf("empty-body section should not render a heading")
	}

	// Every section has an empty body AND env-level instructions are empty -> the region header
	// itself is absent (no dangling heading). Guards on renderable content, not raw slice length.
	allEmpty := baseCtx()
	allEmpty.InstructionSections = []InstructionSection{
		{Name: "a", Instructions: ""},
		{Name: "b", Instructions: ""},
	}
	if out := render(t, allEmpty); strings.Contains(out, regionHeader) {
		t.Errorf("region header should be absent when every section body is empty and env instructions are empty")
	}

	// Instructions are inserted verbatim — a template action in the body text is NOT evaluated.
	verbatim := baseCtx()
	verbatim.Instructions = "Run {{ kc project info }} to discover capabilities."
	if out := render(t, verbatim); !strings.Contains(out, "Run {{ kc project info }} to discover capabilities.") {
		t.Errorf("env instructions must be inserted verbatim (no template evaluation)")
	}
}

// TestTrimmedReferenceMaterialAbsent states the intent of slice 096's trim: the preamble is EAGER —
// every line costs tokens in every session on every pod, read or not — so reference material an
// agent needs rarely lives in a lazily-loaded operator skill instead, and must not creep back here.
// The goldens cannot say this: `-update` would silently bless a return.
//
// This is also the sole guard on the tunnel prose once the golden matrix drops the autostart axis
// (all four goldens then carry CodeTunnelAutoStart's false zero value, so a block restored behind
// `{{ if .CodeTunnelAutoStart }}` renders nothing in every golden and the golden test stays green).
// It only bites because matrixCases() includes an autostart-TRUE context — that case must survive.
func TestTrimmedReferenceMaterialAbsent(t *testing.T) {
	// Each entry: what moved out of the eager preamble, and the literals that would mark its return.
	banned := []struct {
		what     string
		literals []string
	}{
		// The tunnel: how the OPERATOR attaches steers the agent not at all. Gated on the retained
		// CodeTunnelAutoStart field, so both branches' prose is banned, not just the false one.
		{"tunnel narration (## Connectivity)", []string{
			"## Connectivity", "started automatically", "on demand", "VS Code tunnel",
		}},
		// `kc project` guidance -> the /kubecoder-env skill.
		{"`kc project` guidance", []string{
			"## Project build & test automation", "kc project info", "kc project test --project=",
		}},
		// The manual section, pointer and all: the eager line aimed the agent at the 124 KB
		// llms-full.txt dump, while a lazily-loaded skill can aim it at the cheap index.
		{"the manual section", []string{
			"## The KubeCoder manual", "llms-full.txt", "llms.txt", "https://kubecoder.home/help/",
		}},
		// The two boards, their ids and card conventions -> the /trello-usage skill.
		{"Trello reference material", []string{
			"https://trello.com/b/ETTRJ8iW/triage", "https://trello.com/b/QNGUAXri/kanban",
			"6a3d835931a74096c886fdc7", // Triage board id
			"6a3d8360cc19c8b9736ae580", // Triage / Inbox list id
			"6a3d83955c77073033aeceb5", // Kanban board id
			"6a50a059aa1654aa56ba8399", // Kanban / Ready list id
			"6a3d994eff4dfbda3a8310a3", // green KubeCoder label (Triage)
			"6a3d994f49cec2c4b9b10a38", // green KubeCoder label (Kanban)
			"bare GitHub repo name", "Kanban ≤ 60 words", "Triage ≤ 200 words",
		}},
	}
	for _, ctx := range matrixCases() {
		out := render(t, ctx)
		for _, b := range banned {
			for _, lit := range b.literals {
				if strings.Contains(out, lit) {
					t.Errorf("%s is back in the eager preamble (%q rendered) (ctx %+v)", b.what, lit, ctx)
				}
			}
		}
	}
}

// matrixCases is the capability matrix the unconditional sections must survive: every GithubLevel,
// both tunnel modes, both kube write-flags, with and without the instructions region.
//
// The CodeTunnelAutoStart: true case below is load-bearing beyond its own name: it is the ONLY
// autostart-true context left in the package once the goldens drop that axis, and thus the only
// thing that would catch tunnel prose restored behind `{{ if .CodeTunnelAutoStart }}` (see
// TestTrimmedReferenceMaterialAbsent). Do not drop it.
func matrixCases() []Context {
	return []Context{
		baseCtx(),
		{EnvId: "e", Cwd: "c", GithubLevel: "none"},
		{EnvId: "e", Cwd: "c", GithubLevel: "rw", CodeTunnelAutoStart: true,
			Instructions:        "x",
			InstructionSections: []InstructionSection{{Name: "svc", Instructions: "y"}}},
		{EnvId: "e", Cwd: "c", GithubLevel: "none", KubeDevWrite: true, KubePrdWrite: true},
	}
}

// TestCommitAndNotificationNote asserts what survives slice 096's trim of the Trello section: the
// commit strategy and the notification note, unconditionally. Both are UNPROMPTED behaviour — an
// agent must commit correctly and notify at the right moment without being asked — and a skill only
// loads when its description triggers, so these ~2 eager lines must not follow the board reference
// material into one. The notification note carries BOTH halves: the mechanism (the worker-hosted
// `notification` MCP tool) and the trigger rule; the mechanism alone is useless eagerly, since an
// agent that knows how but not when either never notifies or spams.
func TestCommitAndNotificationNote(t *testing.T) {
	for _, ctx := range matrixCases() {
		out := render(t, ctx)
		if !strings.Contains(out, "## Commits & notifications") {
			t.Errorf("commits/notifications header missing (ctx %+v)", ctx)
		}
		if !strings.Contains(out, "Do not create topic branches unless requested") {
			t.Errorf("commit strategy missing (ctx %+v)", ctx)
		}
		// The mechanism: the worker-hosted MCP tool.
		if !strings.Contains(out, "`notification` MCP tool") {
			t.Errorf("notification MCP tool guidance missing (ctx %+v)", ctx)
		}
		// The trigger rule — dropping it drops it on the floor: it is not Trello content, so the
		// board skill will not carry it, and no other skill is in scope.
		for _, trigger := range []string{"over 10", "on completion or when", "let me know", "routine progress"} {
			if !strings.Contains(out, trigger) {
				t.Errorf("notification trigger rule %q missing (ctx %+v)", trigger, ctx)
			}
		}
		// HARD constraint: the host-only send_message script does not exist in an env pod and must
		// never be advertised in one.
		if strings.Contains(out, "send_message") {
			t.Errorf("send_message advertised (does not exist in an env pod) (ctx %+v)", ctx)
		}
	}
}

// TestGoldenByteEqual asserts the Go render is byte-stable across every (github x instructions)
// permutation. The Go worker owns the render; the goldens are regenerated from the template with
// both kube write-flags false (base kubeconfig only). The write-flag dimension is independent and
// covered by Contains-style assertions (TestKubeconfigWriteFlags / TestEnvIdEnvVarDocumented)
// rather than exploding this matrix. The `instr` variant exercises env-level instructions AND
// per-service/tool sections together; the finer-grained region cases (env-only, sections-only,
// empty-body omission) live in TestInstructionsRegion.
//
// CodeTunnelAutoStart is deliberately NOT an axis here: no template reads it since slice 096 cut the
// tunnel prose, so enumerating it would only produce byte-identical golden PAIRS whose names assert
// a distinction the render does not make — a reader could not tell intended identity from a bug.
// The coverage that axis did carry moves to TestTrimmedReferenceMaterialAbsent, which asserts the
// prose stays gone over contexts that include an autostart-true one.
func TestGoldenByteEqual(t *testing.T) {
	instructions := "This env runs the DesignAssistant web app plus its Postgres database."
	sections := []InstructionSection{
		{Name: "web", Instructions: "The web app serves on http://localhost:5000."},
		{Name: "postgres", Instructions: "Postgres listens on :5432; connect as the `app` user."},
	}
	for _, gh := range []string{"rw", "none"} {
		for _, hasInstr := range []bool{true, false} {
			ctx := Context{
				EnvId:       "pvginkel-designassistant-a3efb1",
				Cwd:         "DesignAssistant",
				GithubLevel: gh,
			}
			if hasInstr {
				ctx.Instructions = instructions
				ctx.InstructionSections = sections
			}
			instrS := "noinstr"
			if hasInstr {
				instrS = "instr"
			}
			name := "claude_md_" + gh + "_" + instrS + ".golden"
			got := render(t, ctx)
			if *update {
				if err := os.WriteFile(filepath.Join("testdata", name), []byte(got), 0o644); err != nil {
					t.Fatalf("write golden %s: %v", name, err)
				}
				continue
			}
			want, err := os.ReadFile(filepath.Join("testdata", name))
			if err != nil {
				t.Fatalf("read golden %s: %v", name, err)
			}
			if got != string(want) {
				t.Errorf("%s not byte-equal:\n--- got ---\n%q\n--- want ---\n%q", name, got, string(want))
			}
		}
	}
}

// TestKubeconfigBaseAlwaysListed asserts the base kubeconfig is documented unconditionally,
// regardless of the write present-flags.
func TestKubeconfigBaseAlwaysListed(t *testing.T) {
	out := render(t, baseCtx())
	if !strings.Contains(out, "## Kubernetes access") {
		t.Errorf("Kubernetes access header missing")
	}
	if !strings.Contains(out, "`~/.kube/config`") {
		t.Errorf("base kubeconfig path missing")
	}
	if !strings.Contains(out, "the **default** kubeconfig") {
		t.Errorf("base kubeconfig should be documented as the default")
	}
}

// TestKubeconfigWriteFlags covers the four write present-flag states: each write entry
// appears only when its flag is set.
func TestKubeconfigWriteFlags(t *testing.T) {
	const (
		devEntry = "`~/.kube/config-dev-write`"
		prdEntry = "`~/.kube/config-prd-write`"
		devUsage = "kubectl --kubeconfig ~/.kube/config-dev-write --context dev"
		prdUsage = "kubectl --kubeconfig ~/.kube/config-prd-write --context prd"
	)

	// base only — neither write entry present.
	base := render(t, baseCtx())
	if !strings.Contains(base, "`~/.kube/config`") {
		t.Errorf("base only: base kubeconfig missing")
	}
	if strings.Contains(base, devEntry) {
		t.Errorf("base only: dev-write entry should be absent")
	}
	if strings.Contains(base, prdEntry) {
		t.Errorf("base only: prd-write entry should be absent")
	}

	// dev-write only.
	devCtx := baseCtx()
	devCtx.KubeDevWrite = true
	dev := render(t, devCtx)
	if !strings.Contains(dev, devEntry) {
		t.Errorf("dev-write: dev-write entry missing")
	}
	if !strings.Contains(dev, "context `dev`") {
		t.Errorf("dev-write: context dev missing")
	}
	if !strings.Contains(dev, devUsage) {
		t.Errorf("dev-write: usage missing")
	}
	if strings.Contains(dev, prdEntry) {
		t.Errorf("dev-write: prd-write entry should be absent")
	}

	// prd-write only.
	prdCtx := baseCtx()
	prdCtx.KubePrdWrite = true
	prd := render(t, prdCtx)
	if !strings.Contains(prd, prdEntry) {
		t.Errorf("prd-write: prd-write entry missing")
	}
	if !strings.Contains(prd, "context `prd`") {
		t.Errorf("prd-write: context prd missing")
	}
	if !strings.Contains(prd, prdUsage) {
		t.Errorf("prd-write: usage missing")
	}
	if strings.Contains(prd, devEntry) {
		t.Errorf("prd-write: dev-write entry should be absent")
	}

	// both write flags set.
	bothCtx := baseCtx()
	bothCtx.KubeDevWrite = true
	bothCtx.KubePrdWrite = true
	both := render(t, bothCtx)
	if !strings.Contains(both, devEntry) {
		t.Errorf("both: dev-write entry missing")
	}
	if !strings.Contains(both, prdEntry) {
		t.Errorf("both: prd-write entry missing")
	}
}

// TestEnvIdEnvVarDocumented asserts the render documents the KUBECODER_ENVIRONMENT_ID env
// var (#53) carrying this environment's id, on the kubeconfig discovery surface.
func TestEnvIdEnvVarDocumented(t *testing.T) {
	out := render(t, baseCtx())
	idx := strings.Index(out, "KUBECODER_ENVIRONMENT_ID")
	if idx < 0 {
		t.Fatalf("KUBECODER_ENVIRONMENT_ID env var not documented")
	}
	if !strings.Contains(out[idx:], "pvginkel-designassistant-a3efb1") {
		t.Errorf("env id value missing from env-var documentation")
	}
}
