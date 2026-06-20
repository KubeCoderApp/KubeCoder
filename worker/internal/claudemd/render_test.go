package claudemd

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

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
	if !strings.Contains(rwOut, "read-write") {
		t.Errorf("rw block missing")
	}
	if strings.Contains(rwOut, "read-only") {
		t.Errorf("rw should not contain read-only prose")
	}
	none := baseCtx()
	none.GithubLevel = "none"
	out := render(t, none)
	if !strings.Contains(out, "no** GitHub") {
		t.Errorf("none block missing")
	}
	if strings.Contains(out, "read-write") {
		t.Errorf("none should not contain read-write")
	}
	if strings.Contains(out, "read-only") {
		t.Errorf("none should not contain read-only prose")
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

// TestGoldenByteEqual asserts the Go render is byte-equal to the goldens captured from the
// historical Jinja2 render across every (github x autostart x facts) permutation.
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
				want, err := os.ReadFile(filepath.Join("testdata", name))
				if err != nil {
					t.Fatalf("read golden %s: %v", name, err)
				}
				got := render(t, ctx)
				if got != string(want) {
					t.Errorf("%s not byte-equal:\n--- got ---\n%q\n--- want ---\n%q", name, got, string(want))
				}
			}
		}
	}
}
