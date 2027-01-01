package setup

import (
	"bytes"
	"context"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setupstatus"
)

// writeProjectManifest materialises a checkout at <workRoot>/<dir> carrying a
// `.kubecoder/project.yaml` whose `root` component runs the given setup statements.
func writeProjectManifest(t *testing.T, workRoot, dir string, statements ...string) {
	t.Helper()
	yaml := "projects:\n  root:\n    setup:\n"
	for _, s := range statements {
		yaml += "    - " + s + "\n"
	}
	writeRawProjectManifest(t, workRoot, dir, yaml)
}

// writeRawProjectManifest materialises a checkout at <workRoot>/<dir> carrying the given bytes as
// its `.kubecoder/project.yaml`, valid or not.
func writeRawProjectManifest(t *testing.T, workRoot, dir, yaml string) {
	t.Helper()
	dotdir := filepath.Join(workRoot, dir, ".kubecoder")
	if err := os.MkdirAll(dotdir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dotdir, "project.yaml"), []byte(yaml), 0o600); err != nil {
		t.Fatal(err)
	}
}

// advisoryStepNames lists a status document's steps in sequence order.
func advisoryStepNames(s *contracts.SetupStatus) []string {
	out := make([]string, 0, len(s.Steps))
	for _, step := range s.Steps {
		out = append(out, step.Name)
	}
	return out
}

func equalStrings(got, want []string) bool {
	if len(got) != len(want) {
		return false
	}
	for i := range want {
		if got[i] != want[i] {
			return false
		}
	}
	return true
}

// The walk runs the project setup in every CONFIGURED checkout that carries a manifest, in config
// order, between the package steps and the env's own `setup:` lines — so no env needs a
// `kc project setup` line of its own, and a `setup:` line may depend on a sibling's project setup
// having run. A checkout without a `.kubecoder/project.yaml` contributes no step at all.
func TestAdvisoryWalksEveryConfiguredCheckoutCarryingAManifest(t *testing.T) {
	root := t.TempDir()
	writeProjectManifest(t, root, "primary", "p1", "p2")
	writeProjectManifest(t, root, "sibling", "s1")
	if err := os.MkdirAll(filepath.Join(root, "no-manifest"), 0o755); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot: root,
		Setup:    []string{"make build"},
		RepoDirs: []string{"primary", "no-manifest", "sibling"},
	})
	cfg.Env.Cwd = "primary"

	rec := &recordingRunner{}
	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, gitAuthSettled(), io.Discard)

	// No packages → apt-install is skipped without a subprocess; the walk's statements run in
	// config order, and the env's own setup: line runs after all of them.
	wantRan := []string{"sudo /usr/bin/apt-get update", "p1", "p2", "s1", "make build"}
	if !equalStrings(rec.lines(), wantRan) {
		t.Fatalf("invocations = %v, want %v", rec.lines(), wantRan)
	}

	snap := holder.Snapshot()
	wantSteps := []string{"apt-update", "apt-install", "project-setup-primary", "project-setup-sibling", "setup-1"}
	if !equalStrings(advisoryStepNames(snap), wantSteps) {
		t.Fatalf("steps = %v, want %v (one step per manifest-carrying checkout, before setup-1)", advisoryStepNames(snap), wantSteps)
	}
	steps := stepByName(snap)
	for _, name := range []string{"project-setup-primary", "project-setup-sibling"} {
		if steps[name].Status != contracts.SetupStepStatusSucceeded {
			t.Errorf("%s status = %q, want succeeded", name, steps[name].Status)
		}
		want := "cd " + filepath.Join(root, strings.TrimPrefix(name, "project-setup-")) + " && kc project setup"
		if steps[name].Command != want {
			t.Errorf("%s command = %q, want %q", name, steps[name].Command, want)
		}
	}
	if snap.Overall != contracts.SetupStepStatusSucceeded {
		t.Errorf("overall = %q, want succeeded", snap.Overall)
	}
}

// A checkout whose manifest carries no setup statement is a succeeded step: `setup` never reports
// nothing ran, so the walk shares the runner without inheriting build/test/lint's exit 3.
func TestAdvisoryWalkCheckoutWithoutSetupStatementsSucceeds(t *testing.T) {
	root := t.TempDir()
	writeRawProjectManifest(t, root, "alpha", "projects:\n  root:\n    build: make\n")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot: root,
		RepoDirs: []string{"alpha"},
	})
	cfg.Env.Cwd = "alpha"

	rec := &recordingRunner{}
	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, gitAuthSettled(), io.Discard)

	if want := []string{"sudo /usr/bin/apt-get update"}; !equalStrings(rec.lines(), want) {
		t.Fatalf("invocations = %v, want %v (the checkout has no setup statement)", rec.lines(), want)
	}
	step := stepByName(holder.Snapshot())["project-setup-alpha"]
	if step.Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("project-setup-alpha status = %q, want succeeded", step.Status)
	}
	if !strings.Contains(step.OutputTail, "root: no setup statements — skipped") {
		t.Errorf("project-setup-alpha tail = %q, want the skip line", step.OutputTail)
	}
}

// A failing checkout is its own failed step: it neither stops the walk nor stops the env's own
// `setup:` lines, and its transcript reaches both the status tail and the pod-log relay. Within one
// checkout `setup` still stops at its first failing statement.
func TestAdvisoryWalkContinuesPastAFailingCheckout(t *testing.T) {
	root := t.TempDir()
	writeProjectManifest(t, root, "alpha", "a1", "a2")
	writeProjectManifest(t, root, "beta", "b1")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot: root,
		Setup:    []string{"make build"},
		RepoDirs: []string{"alpha", "beta"},
	})
	cfg.Env.Cwd = "alpha"

	// Calls: 0 = apt-update (ok), 1 = a1 (fail), 2 = b1, 3 = make build. a2 never runs.
	rec := &recordingRunner{failAt: map[int]bool{1: true}, outputs: []string{"", "a1 boom"}}
	holder := setupstatus.New()
	var sink bytes.Buffer
	RunAdvisorySetup(context.Background(), cfg, rec, holder, gitAuthSettled(), &sink)

	wantRan := []string{"sudo /usr/bin/apt-get update", "a1", "b1", "make build"}
	if !equalStrings(rec.lines(), wantRan) {
		t.Fatalf("invocations = %v, want %v (a2 skipped, walk and setup: lines continue)", rec.lines(), wantRan)
	}

	snap := holder.Snapshot()
	steps := stepByName(snap)
	if steps["project-setup-alpha"].Status != contracts.SetupStepStatusFailed {
		t.Errorf("project-setup-alpha status = %q, want failed", steps["project-setup-alpha"].Status)
	}
	for _, want := range []string{"root: a1", "[FAILED]", "a1 boom"} {
		if !strings.Contains(steps["project-setup-alpha"].OutputTail, want) {
			t.Errorf("project-setup-alpha tail = %q, want it to contain %q", steps["project-setup-alpha"].OutputTail, want)
		}
	}
	if steps["project-setup-beta"].Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("project-setup-beta status = %q, want succeeded (the walk continues)", steps["project-setup-beta"].Status)
	}
	if steps["setup-1"].Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("setup-1 status = %q, want succeeded (the env's own lines still run)", steps["setup-1"].Status)
	}
	if snap.Overall != contracts.SetupStepStatusFailed {
		t.Errorf("overall = %q, want failed", snap.Overall)
	}

	relayed := sink.String()
	for _, want := range []string{
		"===== setup step: project-setup-alpha (cd " + filepath.Join(root, "alpha") + " && kc project setup) — output begins =====",
		"a1 boom",
		"===== setup step: project-setup-alpha — output end (status: failed) =====",
	} {
		if !strings.Contains(relayed, want) {
			t.Errorf("relay sink missing %q\n--- relayed ---\n%s", want, relayed)
		}
	}
}

// A walked step's command is the runnable line it is the in-process equivalent of: run through a
// shell as written, it enters the checkout it names — one whose directory needs quoting included —
// and runs `kc project setup` there.
func TestProjectSetupCommandIsARunnableLineNamingTheCheckout(t *testing.T) {
	if got, want := projectSetupCommand(config.ResolveLaunchCwd(config.DefaultWorkRoot, "Architecture")), "cd /work/Architecture && kc project setup"; got != want {
		t.Errorf("command = %q, want %q", got, want)
	}

	bin := t.TempDir()
	if err := os.WriteFile(filepath.Join(bin, "kc"), []byte("#!/bin/sh\necho \"$(pwd) $*\"\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	for _, rel := range []string{"plain", "with space", "it's"} {
		dir := filepath.Join(t.TempDir(), rel)
		if err := os.Mkdir(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		line := projectSetupCommand(dir)
		cmd := exec.Command("/bin/sh", "-c", line)
		cmd.Env = append(os.Environ(), "PATH="+bin+string(os.PathListSeparator)+os.Getenv("PATH"))
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("%q: %v\n%s", line, err, out)
		}
		if got, want := strings.TrimSpace(string(out)), dir+" project setup"; got != want {
			t.Errorf("%q ran %q, want %q", line, got, want)
		}
	}
}

// A walked statement runs in its own checkout, through a shell, with HOME pinned to the env's home
// — the same environment the sequence's own `setup:` lines run in, which is what decides where its
// caches and configs land.
func TestAdvisoryWalkStatementsRunInTheCheckoutWithTheEnvHome(t *testing.T) {
	root := t.TempDir()
	writeProjectManifest(t, root, "repo", "make setup")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: root, RepoDirs: []string{"repo"}})

	rec := &recordingRunner{}
	RunAdvisorySetup(context.Background(), cfg, rec, setupstatus.New(), gitAuthSettled(), io.Discard)

	var found bool
	for _, spec := range rec.specs {
		if spec.Args[0] != "make setup" {
			continue
		}
		found = true
		if !spec.Shell {
			t.Errorf("walked statement should run with Shell:true: %v", spec)
		}
		if want := filepath.Join(root, "repo"); spec.Cwd != want {
			t.Errorf("walked statement cwd = %q, want %q", spec.Cwd, want)
		}
		if !hasHomeOverride(spec.Env, cfg.Home) {
			t.Errorf("walked statement env missing HOME=%s override: %v", cfg.Home, spec.Env)
		}
	}
	if !found {
		t.Fatalf("the walked checkout's statement never ran: %v", rec.lines())
	}
}

// A checkout whose `.kubecoder/project.yaml` is present but unparseable is the walk's other failure
// mode, and it is a recorded FAILED step, not the silent skip an absent manifest gets: no
// subprocess runs for it, the parse error is its tail, and the walk goes on to the next checkout.
// V08 wants each walked checkout's outcome separately visible on GET /status, and a broken manifest
// is one of exactly two ways a checkout fails.
func TestAdvisoryWalkRecordsAMalformedManifestAsItsOwnFailedStep(t *testing.T) {
	root := t.TempDir()
	writeRawProjectManifest(t, root, "broken", "projects:\n  root:\n    setup: [oops\n")
	writeProjectManifest(t, root, "ok", "o1")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot: root,
		RepoDirs: []string{"broken", "ok"},
	})

	rec := &recordingRunner{}
	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, gitAuthSettled(), io.Discard)

	wantRan := []string{"sudo /usr/bin/apt-get update", "o1"}
	if !equalStrings(rec.lines(), wantRan) {
		t.Fatalf("invocations = %v, want %v (nothing runs for the broken checkout)", rec.lines(), wantRan)
	}

	snap := holder.Snapshot()
	wantSteps := []string{"apt-update", "apt-install", "project-setup-broken", "project-setup-ok"}
	if !equalStrings(advisoryStepNames(snap), wantSteps) {
		t.Fatalf("steps = %v, want %v (the broken checkout has its own step)", advisoryStepNames(snap), wantSteps)
	}
	steps := stepByName(snap)
	if steps["project-setup-broken"].Status != contracts.SetupStepStatusFailed {
		t.Errorf("project-setup-broken status = %q, want failed", steps["project-setup-broken"].Status)
	}
	if !strings.Contains(steps["project-setup-broken"].OutputTail, "malformed .kubecoder/project.yaml") {
		t.Errorf("project-setup-broken tail = %q, want the parse error", steps["project-setup-broken"].OutputTail)
	}
	if want := "cd " + filepath.Join(root, "broken") + " && kc project setup"; steps["project-setup-broken"].Command != want {
		t.Errorf("project-setup-broken command = %q, want %q (the failed step names its checkout too)", steps["project-setup-broken"].Command, want)
	}
	if steps["project-setup-ok"].Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("project-setup-ok status = %q, want succeeded (the walk continues)", steps["project-setup-ok"].Status)
	}
	if snap.Overall != contracts.SetupStepStatusFailed {
		t.Errorf("overall = %q, want failed", snap.Overall)
	}
}
