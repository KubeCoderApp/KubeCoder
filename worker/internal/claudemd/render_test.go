package claudemd

import (
	"flag"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/manual"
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
		EnvId:         "pvginkel-designassistant-a3efb1",
		Cwd:           "DesignAssistant",
		GithubLevel:   "rw",
		ControllerURL: prdControllerURL,
	}
}

// prdControllerURL is the in-cluster controller base URL as the chart injects it into an env pod
// (KUBECODER_CONTROLLER_URL). Tests that assert the manual link is *rendered from config* use a
// different value deliberately — see TestManualPointerBuiltFromControllerURL.
const prdControllerURL = "http://kubecoder-controller:8080"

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

func TestTunnelAutostartConditional(t *testing.T) {
	on := baseCtx()
	on.CodeTunnelAutoStart = true
	if !strings.Contains(render(t, on), "started automatically") {
		t.Errorf("autostart text missing")
	}
	off := baseCtx()
	off.CodeTunnelAutoStart = false
	if !strings.Contains(render(t, off), "on demand") {
		t.Errorf("on-demand text missing")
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

// TestProjectAutomationBlock asserts the static `kc project` build/test block is rendered
// unconditionally — present regardless of GithubLevel, CodeTunnelAutoStart, and the instructions
// region — and keeps the `kc project info` pointer prominent. The block advertises no exit-2 form:
// the `--project` scoping example always carries an execution verb.
func TestProjectAutomationBlock(t *testing.T) {
	cases := []Context{
		baseCtx(),
		{EnvId: "e", Cwd: "c", GithubLevel: "none"},
		{EnvId: "e", Cwd: "c", GithubLevel: "rw", CodeTunnelAutoStart: true,
			Instructions:        "x",
			InstructionSections: []InstructionSection{{Name: "svc", Instructions: "y"}}},
		{EnvId: "e", Cwd: "c", GithubLevel: "none", KubeDevWrite: true, KubePrdWrite: true},
	}
	for _, ctx := range cases {
		out := render(t, ctx)
		if !strings.Contains(out, "## Project build & test automation") {
			t.Errorf("project automation header missing (ctx %+v)", ctx)
		}
		if !strings.Contains(out, "`kc project info`") {
			t.Errorf("`kc project info` pointer missing (ctx %+v)", ctx)
		}
		if !strings.Contains(out, "kc project test --project=worker") {
			t.Errorf("verb-carrying --project example missing (ctx %+v)", ctx)
		}
		// The operator's verb-less `kc project --project=<project>` form is an exit-2
		// cobra error and must never be advertised.
		if strings.Contains(out, "kc project --project=") {
			t.Errorf("verb-less --project form (exit-2) advertised (ctx %+v)", ctx)
		}
	}
}

// matrixCases is the capability matrix the unconditional sections must survive: every GithubLevel,
// both tunnel modes, both kube write-flags, with and without the instructions region.
func matrixCases() []Context {
	return []Context{
		baseCtx(),
		{EnvId: "e", Cwd: "c", GithubLevel: "none", ControllerURL: prdControllerURL},
		{EnvId: "e", Cwd: "c", GithubLevel: "rw", CodeTunnelAutoStart: true,
			ControllerURL:       prdControllerURL,
			Instructions:        "x",
			InstructionSections: []InstructionSection{{Name: "svc", Instructions: "y"}}},
		{EnvId: "e", Cwd: "c", GithubLevel: "none", KubeDevWrite: true, KubePrdWrite: true,
			ControllerURL: prdControllerURL},
	}
}

// TestIssueLogAndNotificationsSection asserts the fixed Trello issue-log + commit + notification
// section renders unconditionally — present regardless of GithubLevel, CodeTunnelAutoStart, the kube
// write-flags, and the instructions region. It is the sync of the operator's canonical global
// CLAUDE.md: the two boards WITH their MCP board/list/label ids (they are live wiring in an env —
// the Trello MCP server is registered in the shared home), the commit strategy, the card
// conventions, and the notification rule — whose one env adaptation is the worker-hosted
// `notification` MCP tool, never the host-only `send_message` path (no KubeCoder checkout in a pod).
func TestIssueLogAndNotificationsSection(t *testing.T) {
	for _, ctx := range matrixCases() {
		out := render(t, ctx)
		if !strings.Contains(out, "## Issue log, commits & notifications") {
			t.Errorf("issue-log/commits/notifications header missing (ctx %+v)", ctx)
		}
		// Part 1 — the two-board Trello model: both board URLs plus the tag-per-repo rule.
		if !strings.Contains(out, "https://trello.com/b/ETTRJ8iW/triage") {
			t.Errorf("Triage board URL missing (ctx %+v)", ctx)
		}
		if !strings.Contains(out, "https://trello.com/b/QNGUAXri/kanban") {
			t.Errorf("Kanban board URL missing (ctx %+v)", ctx)
		}
		if !strings.Contains(out, "bare GitHub repo name") {
			t.Errorf("tag-per-repo rule missing (ctx %+v)", ctx)
		}
		// Part 2 — the board/list/label MCP ids the boards are actually driven by (a board id, a
		// list id from each board, and both project-label ids).
		for _, id := range []string{
			"6a3d835931a74096c886fdc7", // Triage board
			"6a3d8360cc19c8b9736ae580", // Triage / Inbox list
			"6a3d83955c77073033aeceb5", // Kanban board
			"6a50a059aa1654aa56ba8399", // Kanban / Ready list
			"6a3d994eff4dfbda3a8310a3", // green KubeCoder label (Triage)
			"6a3d994f49cec2c4b9b10a38", // green KubeCoder label (Kanban)
		} {
			if !strings.Contains(out, id) {
				t.Errorf("MCP id %s missing (ctx %+v)", id, ctx)
			}
		}
		// Part 3 — the commit strategy carried over from the canonical text.
		if !strings.Contains(out, "Do not create topic branches unless requested") {
			t.Errorf("commit strategy missing (ctx %+v)", ctx)
		}
		// Part 4 — the notification path is the worker-hosted MCP tool, not a host script.
		if !strings.Contains(out, "`notification` MCP tool") {
			t.Errorf("notification MCP tool guidance missing (ctx %+v)", ctx)
		}
		// HARD constraint: the host-only send_message path never appears in an env-pod preamble.
		if strings.Contains(out, "send_message") {
			t.Errorf("send_message advertised (does not exist in an env pod) (ctx %+v)", ctx)
		}
		// The regression this section's sync is about: the old hedge claimed Trello might not be
		// wired into the env. It is (the MCP server is registered in the shared home), so the hedge
		// must be gone — asserting the block merely *exists* would not catch its return.
		for _, hedge := range []string{
			"convention honoured when you have board access",
			"not a promise that a Trello tool is wired",
		} {
			if strings.Contains(out, hedge) {
				t.Errorf("stale hedge %q still rendered (ctx %+v)", hedge, ctx)
			}
		}
	}
}

// TestManualPointerRendersInEveryContext asserts the manual section is unconditional and carries the
// human-facing address — the same literal `kc`'s help footer uses (internal/manual.URL, the drift
// guard: the two must never disagree).
func TestManualPointerRendersInEveryContext(t *testing.T) {
	for _, ctx := range matrixCases() {
		out := render(t, ctx)
		if !strings.Contains(out, "## The KubeCoder manual") {
			t.Errorf("manual section missing (ctx %+v)", ctx)
		}
		if !strings.Contains(out, manual.URL) {
			t.Errorf("human-facing manual URL %q missing (ctx %+v)", manual.URL, ctx)
		}
		if !strings.Contains(out, prdControllerURL+"/help/llms-full.txt") {
			t.Errorf("machine-readable manual URL missing (ctx %+v)", ctx)
		}
	}
}

// TestManualPointerBuiltFromControllerURL is the M-3 guard: the in-cluster URL is rendered from the
// deployment-supplied controller origin, not baked into the template. A template that hardcoded the
// prd origin would pass a test asserting only the prd literal — so this renders a DIFFERENT origin
// and demands it comes back out. It also covers the trailing-slash join (no `//help/`) and the
// llms-full.txt-not-llms.txt choice (the index's absolute links are unfetchable from an env pod).
func TestManualPointerBuiltFromControllerURL(t *testing.T) {
	ctx := baseCtx()
	ctx.ControllerURL = "http://kubecoder-controller.other-ns.svc:9090"
	out := render(t, ctx)
	if !strings.Contains(out, "http://kubecoder-controller.other-ns.svc:9090/help/llms-full.txt") {
		t.Errorf("manual URL not built from the context's ControllerURL:\n%s", out)
	}
	if strings.Contains(out, prdControllerURL) {
		t.Errorf("a controller origin is baked into the template (prd literal rendered for another env)")
	}
	// The agent is pointed at the inlined single file, never the link index it cannot follow.
	if strings.Contains(out, "/help/llms.txt") {
		t.Errorf("preamble points at the llms.txt index, whose absolute links an env pod cannot fetch")
	}

	// A trailing slash on the configured base must not yield a `//help/` path.
	slashed := baseCtx()
	slashed.ControllerURL = "http://kubecoder-controller:8080/"
	out = render(t, slashed)
	if strings.Contains(out, "//help/") {
		t.Errorf("trailing slash on the base produced a doubled separator:\n%s", out)
	}
	if !strings.Contains(out, prdControllerURL+"/help/llms-full.txt") {
		t.Errorf("trailing-slash base did not normalize to a single separator:\n%s", out)
	}
}

// TestManualPointerOmittedWithoutControllerURL: an unset KUBECODER_CONTROLLER_URL is a reachable
// state (config.Load defaults it to ""). The machine-readable line is then omitted ENTIRELY — never
// a half-built `/help/llms-full.txt` or `http:///help/…`, which the agent would try to fetch and get
// a 404 from. The human-facing address still renders, so the section never goes empty.
func TestManualPointerOmittedWithoutControllerURL(t *testing.T) {
	ctx := baseCtx()
	ctx.ControllerURL = ""
	out := render(t, ctx)
	if !strings.Contains(out, "## The KubeCoder manual") {
		t.Errorf("manual section must still render without a controller URL:\n%s", out)
	}
	if !strings.Contains(out, manual.URL) {
		t.Errorf("human-facing manual URL missing without a controller URL:\n%s", out)
	}
	if strings.Contains(out, "llms-full.txt") {
		t.Errorf("half-built machine-readable URL rendered with no controller origin:\n%s", out)
	}
}

// TestGoldenByteEqual asserts the Go render is byte-stable across every
// (github x autostart x instructions) permutation. The Go worker owns the render; the goldens are
// regenerated from the template with both kube write-flags false (base kubeconfig only).
// The write-flag dimension is independent and covered by Contains-style assertions
// (TestKubeconfigWriteFlags / TestEnvIdEnvVarDocumented) rather than exploding this matrix. The
// `instr` variant exercises env-level instructions AND per-service/tool sections together; the
// finer-grained region cases (env-only, sections-only, empty-body omission) live in
// TestInstructionsRegion.
func TestGoldenByteEqual(t *testing.T) {
	instructions := "This env runs the DesignAssistant web app plus its Postgres database."
	sections := []InstructionSection{
		{Name: "web", Instructions: "The web app serves on http://localhost:5000."},
		{Name: "postgres", Instructions: "Postgres listens on :5432; connect as the `app` user."},
	}
	for _, gh := range []string{"rw", "none"} {
		for _, auto := range []bool{true, false} {
			for _, hasInstr := range []bool{true, false} {
				ctx := Context{
					EnvId:               "pvginkel-designassistant-a3efb1",
					Cwd:                 "DesignAssistant",
					GithubLevel:         gh,
					CodeTunnelAutoStart: auto,
					ControllerURL:       prdControllerURL,
				}
				if hasInstr {
					ctx.Instructions = instructions
					ctx.InstructionSections = sections
				}
				autoS := "ondemand"
				if auto {
					autoS = "autostart"
				}
				instrS := "noinstr"
				if hasInstr {
					instrS = "instr"
				}
				name := "claude_md_" + gh + "_" + autoS + "_" + instrS + ".golden"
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
