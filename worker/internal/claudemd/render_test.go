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

func TestFactsBlock(t *testing.T) {
	withFacts := baseCtx()
	withFacts.Facts = []string{"The web app serves on :5000.", "Postgres on :5432."}
	out := render(t, withFacts)
	if !strings.Contains(out, "## Project facts") {
		t.Errorf("facts header missing")
	}
	if !strings.Contains(out, "- The web app serves on :5000.") {
		t.Errorf("fact 1 missing")
	}
	if !strings.Contains(out, "- Postgres on :5432.") {
		t.Errorf("fact 2 missing")
	}
	noFacts := baseCtx()
	if strings.Contains(render(t, noFacts), "## Project facts") {
		t.Errorf("facts header should be absent when no facts")
	}
}

// TestProjectAutomationBlock asserts the static `kc project` build/test block is rendered
// unconditionally — present regardless of GithubLevel, CodeTunnelAutoStart, and Facts — and
// keeps the `kc project info` pointer prominent. The block advertises no exit-2 form: the
// `--project` scoping example always carries an execution verb.
func TestProjectAutomationBlock(t *testing.T) {
	cases := []Context{
		baseCtx(),
		{EnvId: "e", Cwd: "c", GithubLevel: "none"},
		{EnvId: "e", Cwd: "c", GithubLevel: "rw", CodeTunnelAutoStart: true, Facts: []string{"x"}},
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

// TestGoldenByteEqual asserts the Go render is byte-stable across every
// (github x autostart x facts) permutation. The Go worker owns the render; the goldens are
// regenerated from the template with both kube write-flags false (base kubeconfig only).
// The write-flag dimension is independent and covered by Contains-style assertions
// (TestKubeconfigWriteFlags / TestEnvIdEnvVarDocumented) rather than exploding this matrix.
func TestGoldenByteEqual(t *testing.T) {
	facts := []string{"The web app serves on :5000.", "Postgres on :5432."}
	for _, gh := range []string{"rw", "none"} {
		for _, auto := range []bool{true, false} {
			for _, hasFacts := range []bool{true, false} {
				ctx := Context{
					EnvId:               "pvginkel-designassistant-a3efb1",
					Cwd:                 "DesignAssistant",
					GithubLevel:         gh,
					CodeTunnelAutoStart: auto,
				}
				if hasFacts {
					ctx.Facts = facts
				}
				autoS := "ondemand"
				if auto {
					autoS = "autostart"
				}
				factsS := "nofacts"
				if hasFacts {
					factsS = "facts"
				}
				name := "claude_md_" + gh + "_" + autoS + "_" + factsS + ".golden"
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
