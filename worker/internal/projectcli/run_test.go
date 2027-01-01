package projectcli

import (
	"bytes"
	"fmt"
	"io"
	"strings"
	"testing"

	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
)

// fakeRunner records every spec it is asked to run and scripts failure + combined output per
// statement — no real subprocess. It is the injected wexec.Runner seam; like the real runner it
// streams the output to Spec.Output when that is set and returns none.
type fakeRunner struct {
	specs []wexec.Spec
	fail  map[string]bool   // statement -> return a non-zero (error) result
	out   map[string]string // statement -> combined captured output
}

func (f *fakeRunner) Run(spec wexec.Spec) (string, error) {
	f.specs = append(f.specs, spec)
	stmt := spec.Args[0]
	out := f.out[stmt]
	if spec.Output != nil {
		io.WriteString(spec.Output, out)
		out = ""
	}
	if f.fail[stmt] {
		return out, fmt.Errorf("command failed: %s", stmt)
	}
	return out, nil
}

func (f *fakeRunner) ran() []string {
	out := make([]string, len(f.specs))
	for i, s := range f.specs {
		out[i] = s.Args[0]
	}
	return out
}

// depsFor builds a Deps over an in-memory manifest + a fake runner (present-file case).
func depsFor(yaml string, runner wexec.Runner) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	return Deps{
		Source: func() ([]byte, bool) { return []byte(yaml), true },
		Runner: runner,
		Pwd:    "/repo",
		Out:    &out,
		Err:    &errb,
	}, &out, &errb
}

// twoCompFor renders the two-component fixture (alpha: a1, a2; beta: b1) under an arbitrary verb
// key, so the per-verb stopping rule is asserted for each of the four verbs off one shape.
func twoCompFor(verb string) string {
	return fmt.Sprintf(`
projects:
  alpha:
    %[1]s:
    - a1
    - a2
  beta:
    %[1]s: b1
`, verb)
}

// With no tail (the fan-out's Deps), success prints one terse [  OK  ] line per statement and
// DISCARDS the command output — for every verb, including the two that carry on past a failure.
func TestRunVerbSuccessDiscardsOutput(t *testing.T) {
	for _, verb := range []string{VerbSetup, VerbBuild, VerbTest, VerbLint} {
		t.Run(verb, func(t *testing.T) {
			r := &fakeRunner{out: map[string]string{"a1": "noise-1", "a2": "noise-2", "b1": "noise-3"}}
			d, out, _ := depsFor(twoCompFor(verb), r)

			if code := RunVerb(d, verb, nil, false); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			for _, want := range []string{
				"alpha: a1    [  OK  ]",
				"alpha: a2    [  OK  ]",
				"beta: b1    [  OK  ]",
			} {
				if !strings.Contains(out.String(), want) {
					t.Errorf("missing status line %q; got:\n%s", want, out.String())
				}
			}
			for _, noise := range []string{"noise-1", "noise-2", "noise-3"} {
				if strings.Contains(out.String(), noise) {
					t.Errorf("success must discard command output, but found %q; got:\n%s", noise, out.String())
				}
			}
			if !equal(r.ran(), []string{"a1", "a2", "b1"}) {
				t.Errorf("ran %v, want [a1 a2 b1] in file order", r.ran())
			}
		})
	}
}

// setup and build stop at the first failing statement: later statements AND later components do not
// run, the command exits non-zero, and the failing command's output is dumped after the [FAILED]
// line. Their statements are ordered (install, then build), so everything after a failure would run
// against a broken tree.
func TestRunVerbFailFast(t *testing.T) {
	for _, verb := range []string{VerbSetup, VerbBuild} {
		t.Run(verb, func(t *testing.T) {
			r := &fakeRunner{
				fail: map[string]bool{"a2": true},
				out:  map[string]string{"a2": "boom-trace"},
			}
			d, out, _ := depsFor(twoCompFor(verb), r)

			if code := RunVerb(d, verb, nil, false); code != exitError {
				t.Fatalf("exit = %d, want %d (fail-fast)", code, exitError)
			}
			if !equal(r.ran(), []string{"a1", "a2"}) {
				t.Errorf("ran %v, want [a1 a2] (b1 must NOT run after a2 fails)", r.ran())
			}
			if !strings.Contains(out.String(), "alpha: a2    [FAILED]") {
				t.Errorf("missing [FAILED] line; got:\n%s", out.String())
			}
			if !strings.Contains(out.String(), "boom-trace") {
				t.Errorf("failure must dump the failing command's output; got:\n%s", out.String())
			}
			if strings.Contains(out.String(), "beta:") {
				t.Errorf("beta must not appear after fail-fast; got:\n%s", out.String())
			}
		})
	}
}

// test and lint run EVERY statement: a failing one dumps its output and marks the run non-zero, and
// the remaining statements of that component and of every later component still run. The success
// path is unchanged by that — a passing statement after the failure still prints its marker alone.
func TestRunVerbContinuesAfterFailingStatement(t *testing.T) {
	for _, verb := range []string{VerbTest, VerbLint} {
		t.Run(verb, func(t *testing.T) {
			r := &fakeRunner{
				fail: map[string]bool{"a1": true},
				out:  map[string]string{"a1": "boom-trace", "a2": "noise-2", "b1": "noise-3"},
			}
			d, out, _ := depsFor(twoCompFor(verb), r)

			if code := RunVerb(d, verb, nil, false); code != exitError {
				t.Fatalf("exit = %d, want %d (a statement failed)", code, exitError)
			}
			if !equal(r.ran(), []string{"a1", "a2", "b1"}) {
				t.Errorf("ran %v, want [a1 a2 b1] (a failing statement must not end the run)", r.ran())
			}
			for _, want := range []string{
				"alpha: a1    [FAILED]",
				"boom-trace",
				"alpha: a2    [  OK  ]",
				"beta: b1    [  OK  ]",
			} {
				if !strings.Contains(out.String(), want) {
					t.Errorf("missing %q; got:\n%s", want, out.String())
				}
			}
			for _, noise := range []string{"noise-2", "noise-3"} {
				if strings.Contains(out.String(), noise) {
					t.Errorf("a passing statement after a failure must still discard its output, found %q; got:\n%s", noise, out.String())
				}
			}
		})
	}
}

// A component with no statements for the verb is a one-line skip note, not a status line and not a
// failure; a later component still runs.
func TestRunVerbSkipsEmptyComponent(t *testing.T) {
	yaml := `
projects:
  root:
    setup: only-setup
  worker:
    build: go-build
`
	r := &fakeRunner{}
	d, out, _ := depsFor(yaml, r)

	if code := RunVerb(d, VerbBuild, nil, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "root: no build statements — skipped") {
		t.Errorf("missing skip note; got:\n%s", out.String())
	}
	if strings.Contains(out.String(), "root:") && strings.Contains(out.String(), "[  OK  ]") &&
		strings.Contains(out.String(), "root: only-setup") {
		t.Errorf("a skip must not print a status line for root; got:\n%s", out.String())
	}
	if !equal(r.ran(), []string{"go-build"}) {
		t.Errorf("ran %v, want [go-build] (only the worker component has a build)", r.ran())
	}
}

// When nothing ran in the requested scope, build, test and lint exit ExitNothingRan (3): with no
// --project when no component has statements for the verb, and with --project naming only components
// that have none. The skip lines stay and no statement runs.
func TestRunVerbNothingRan(t *testing.T) {
	yaml := `
projects:
  root:
    setup: only-setup
  worker:
    setup: worker-setup
    %s: worker-stmt
`
	for _, verb := range []string{VerbBuild, VerbTest, VerbLint} {
		t.Run(verb, func(t *testing.T) {
			other := VerbBuild
			if verb == VerbBuild {
				other = VerbTest
			}
			cases := []struct {
				name     string
				key      string
				selected []string
				skips    []string
			}{
				{"no component has any", other, nil, []string{"root", "worker"}},
				{"the selected component has none", verb, []string{"root"}, []string{"root"}},
			}
			for _, c := range cases {
				t.Run(c.name, func(t *testing.T) {
					r := &fakeRunner{}
					d, out, _ := depsFor(fmt.Sprintf(yaml, c.key), r)

					if code := RunVerb(d, verb, c.selected, false); code != ExitNothingRan {
						t.Fatalf("exit = %d, want %d (nothing ran)", code, ExitNothingRan)
					}
					if len(r.ran()) != 0 {
						t.Errorf("ran %v, want none", r.ran())
					}
					for _, name := range c.skips {
						if want := name + ": no " + verb + " statements — skipped"; !strings.Contains(out.String(), want) {
							t.Errorf("missing skip line %q; got:\n%s", want, out.String())
						}
					}
				})
			}
		})
	}
}

// In a mixed selection the exit code comes from the components that ran — 0 when they passed, 1 when
// one failed, never ExitNothingRan — and the skipped component's line stays in the output.
func TestRunVerbMixedScopeCodeFromComponentsThatRan(t *testing.T) {
	for _, verb := range []string{VerbBuild, VerbTest, VerbLint} {
		t.Run(verb, func(t *testing.T) {
			yaml := fmt.Sprintf(`
projects:
  root:
    setup: only-setup
  worker:
    %s: worker-stmt
`, verb)
			for _, c := range []struct {
				name string
				fail bool
				want int
			}{
				{"passing", false, 0},
				{"failing", true, exitError},
			} {
				t.Run(c.name, func(t *testing.T) {
					r := &fakeRunner{fail: map[string]bool{"worker-stmt": c.fail}}
					d, out, _ := depsFor(yaml, r)

					if code := RunVerb(d, verb, nil, false); code != c.want {
						t.Fatalf("exit = %d, want %d", code, c.want)
					}
					if want := "root: no " + verb + " statements — skipped"; !strings.Contains(out.String(), want) {
						t.Errorf("missing skip line %q; got:\n%s", want, out.String())
					}
					if !equal(r.ran(), []string{"worker-stmt"}) {
						t.Errorf("ran %v, want [worker-stmt]", r.ran())
					}
				})
			}
		})
	}
}

// setup keeps exit 0 when it has nothing to do — through RunVerb and through RunManifest, the entry
// the pod-start setup walk and the remote fan-out share.
func TestSetupNothingToDoExitsZero(t *testing.T) {
	yaml := "projects:\n  root:\n    build: only-build\n"
	r := &fakeRunner{}
	d, out, _ := depsFor(yaml, r)
	if code := RunVerb(d, VerbSetup, nil, false); code != 0 {
		t.Fatalf("RunVerb exit = %d, want 0 (setup never reports nothing ran)", code)
	}
	if !strings.Contains(out.String(), "root: no setup statements — skipped") {
		t.Errorf("missing skip line; got:\n%s", out.String())
	}

	m, _, err := Load(d)
	if err != nil {
		t.Fatal(err)
	}
	if code := RunManifest(d, m, VerbSetup, nil); code != 0 {
		t.Errorf("RunManifest exit = %d, want 0 (setup never reports nothing ran)", code)
	}
	if len(r.ran()) != 0 {
		t.Errorf("ran %v, want none", r.ran())
	}
}

// -v/--verbose relays raw output for PASSING commands too (not just the failing one), for every verb.
func TestRunVerbVerboseRelaysPassingOutput(t *testing.T) {
	for _, verb := range []string{VerbSetup, VerbBuild, VerbTest, VerbLint} {
		t.Run(verb, func(t *testing.T) {
			r := &fakeRunner{out: map[string]string{"a1": "verbose-a1", "a2": "verbose-a2", "b1": "verbose-b1"}}
			d, out, _ := depsFor(twoCompFor(verb), r)

			if code := RunVerb(d, verb, nil, true); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			for _, want := range []string{"verbose-a1", "verbose-a2", "verbose-b1"} {
				if !strings.Contains(out.String(), want) {
					t.Errorf("verbose must relay passing output %q; got:\n%s", want, out.String())
				}
			}
		})
	}
}

const threeCompYAML = `
projects:
  root:
    build: R
  frontend:
    build: F
  backend:
    build: B
`

// --project selection: single / comma-list / repeated / default-all all resolve to the right subset,
// and the subset always runs in FILE order (not selection order).
func TestRunVerbSelection(t *testing.T) {
	cases := []struct {
		name     string
		selected []string
		want     []string
	}{
		{"default all", nil, []string{"R", "F", "B"}},
		{"single", []string{"frontend"}, []string{"F"}},
		{"comma-list", []string{"frontend,backend"}, []string{"F", "B"}}, // note: cli-layer StringSlice pre-splits; passed here as one accumulated slice
		{"repeated union", []string{"backend", "frontend"}, []string{"F", "B"}},
		{"trailing empty token ignored", []string{"frontend", ""}, []string{"F"}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			// The runner receives already-split tokens (the cli layer's StringSlice comma-splits); model
			// the comma-list case by splitting here to match that contract.
			selected := c.selected
			if len(selected) == 1 && strings.Contains(selected[0], ",") {
				selected = strings.Split(selected[0], ",")
			}
			r := &fakeRunner{}
			d, _, _ := depsFor(threeCompYAML, r)
			if code := RunVerb(d, VerbBuild, selected, false); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if !equal(r.ran(), c.want) {
				t.Errorf("ran %v, want %v (file order)", r.ran(), c.want)
			}
		})
	}
}

// An unknown component in the selection is a usage-style error (exit 2) raised before any statement
// runs, for every verb — a selection that would also have run nothing is still exit 2, not 3. The
// selection carries positional names and `--project` values alike, so the message calls the name a
// component, never a `--project` value.
func TestRunVerbUnknownComponent(t *testing.T) {
	for _, verb := range []string{VerbSetup, VerbBuild, VerbTest, VerbLint} {
		t.Run(verb, func(t *testing.T) {
			r := &fakeRunner{}
			d, _, errb := depsFor(threeCompYAML, r)

			code := RunVerb(d, verb, []string{"frontend", "bogus"}, false)
			if code != exitUsage {
				t.Fatalf("exit = %d, want %d (unknown component)", code, exitUsage)
			}
			if len(r.ran()) != 0 {
				t.Errorf("ran %v, want none (unknown component rejected before running)", r.ran())
			}
			want := "kc project: unknown component(s): bogus (known: root, frontend, backend)\n"
			if errb.String() != want {
				t.Errorf("stderr = %q, want %q (names the unknown component and the known ones)", errb.String(), want)
			}
		})
	}
}

// An absent project.yaml makes an execution verb fail loudly and non-zero (WK-13) — distinct from
// info's exit-0 case, from a malformed file, and from a nothing-ran run (exit 3).
func TestRunVerbAbsentFile(t *testing.T) {
	for _, verb := range []string{VerbSetup, VerbBuild, VerbTest, VerbLint} {
		t.Run(verb, func(t *testing.T) {
			var out, errb bytes.Buffer
			r := &fakeRunner{}
			d := Deps{
				Source: func() ([]byte, bool) { return nil, false },
				Runner: r,
				Pwd:    "/repo",
				Out:    &out,
				Err:    &errb,
			}
			code := RunVerb(d, verb, nil, false)
			if code != exitError {
				t.Fatalf("exit = %d, want %d (absent file, WK-13)", code, exitError)
			}
			if len(r.ran()) != 0 {
				t.Errorf("no statement should run on an absent file; ran %v", r.ran())
			}
			want := "kc project: this project is not set up — no .kubecoder/project.yaml found in /repo (run `kc project info`)\n"
			if msg := errb.String(); msg != want {
				t.Errorf("absent-file error = %q, want %q (names the directory searched, points at `kc project info`)", msg, want)
			}
		})
	}
}

// A malformed project.yaml is a loud, non-zero error (distinct wording from the absent case).
func TestRunVerbMalformedFile(t *testing.T) {
	r := &fakeRunner{}
	d, _, errb := depsFor("projects:\n  root:\n    bogus: x\n", r)
	code := RunVerb(d, VerbBuild, nil, false)
	if code != exitError {
		t.Fatalf("exit = %d, want %d (malformed file)", code, exitError)
	}
	if len(r.ran()) != 0 {
		t.Errorf("no statement should run on a malformed file; ran %v", r.ran())
	}
	if !strings.Contains(errb.String(), "malformed .kubecoder/project.yaml") {
		t.Errorf("malformed-file error must be clear; got:\n%s", errb.String())
	}
}

// The runner runs each component's statements in that component's resolved cwd.
func TestRunVerbResolvesCwd(t *testing.T) {
	yaml := `
projects:
  root:
    build: R
  frontend:
    build: F
  api:
    cwd: services/api
    build: A
`
	r := &fakeRunner{}
	d, _, _ := depsFor(yaml, r)
	if code := RunVerb(d, VerbBuild, nil, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	wantCwd := map[string]string{
		"R": "/repo",              // root -> repo root
		"F": "/repo/frontend",     // default = key as subfolder
		"A": "/repo/services/api", // explicit relative cwd joined under the repo root
	}
	for _, spec := range r.specs {
		stmt := spec.Args[0]
		if !spec.Shell {
			t.Errorf("statement %q must run with Shell:true", stmt)
		}
		if spec.Cwd != wantCwd[stmt] {
			t.Errorf("statement %q ran in cwd %q, want %q", stmt, spec.Cwd, wantCwd[stmt])
		}
	}
}

// ResolveCwd covers the default-to-key, root-is-repo-root, and explicit-absolute/relative rules.
func TestResolveCwd(t *testing.T) {
	cases := []struct {
		comp Component
		want string
	}{
		{Component{Name: "root"}, "/repo"},
		{Component{Name: "frontend"}, "/repo/frontend"},
		{Component{Name: "api", Cwd: "services/api"}, "/repo/services/api"},
		{Component{Name: "abs", Cwd: "/opt/thing"}, "/opt/thing"},
		{Component{Name: "root", Cwd: "custom"}, "/repo/custom"}, // explicit cwd overrides the root default
	}
	for _, c := range cases {
		if got := ResolveCwd("/repo", c.comp); got != c.want {
			t.Errorf("ResolveCwd(/repo, %+v) = %q, want %q", c.comp, got, c.want)
		}
	}
}

// Load signals: found+parsed, absent (found=false, no error), malformed (found=true, error).
func TestLoadSignals(t *testing.T) {
	present := Deps{Source: func() ([]byte, bool) { return []byte("projects:\n  root:\n    setup: a\n"), true }}
	if m, found, err := Load(present); err != nil || !found || len(m.Components) != 1 {
		t.Errorf("present: got m=%v found=%v err=%v, want a 1-component manifest, found, no error", m, found, err)
	}

	absent := Deps{Source: func() ([]byte, bool) { return nil, false }}
	if m, found, err := Load(absent); err != nil || found || m != nil {
		t.Errorf("absent: got m=%v found=%v err=%v, want nil, false, no error", m, found, err)
	}

	malformed := Deps{Source: func() ([]byte, bool) { return []byte("bogus: 1\n"), true }}
	if _, found, err := Load(malformed); err == nil || !found {
		t.Errorf("malformed: got found=%v err=%v, want found=true and a non-nil error", found, err)
	}
}

// Deps.Env is the environment every statement runs with: its zero value hands the child a nil env
// (inherit the caller's own — what the CLI and the fan-out want), and a set one reaches every
// statement's spec, which is how the worker's pod-start walk pins HOME to the env's home.
func TestRunVerbPassesDepsEnvToEveryStatement(t *testing.T) {
	r := &fakeRunner{}
	d, _, _ := depsFor(twoCompFor(VerbSetup), r)
	if code := RunVerb(d, VerbSetup, nil, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	for _, spec := range r.specs {
		if spec.Env != nil {
			t.Errorf("statement %q ran with env %v, want nil (inherit the caller's own)", spec.Args[0], spec.Env)
		}
	}

	env := []string{"HOME=/env/home", "PATH=/usr/bin"}
	r = &fakeRunner{}
	d, _, _ = depsFor(twoCompFor(VerbSetup), r)
	d.Env = env
	if code := RunVerb(d, VerbSetup, nil, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(r.specs) != 3 {
		t.Fatalf("ran %v, want three statements", r.ran())
	}
	for _, spec := range r.specs {
		if !equal(spec.Env, env) {
			t.Errorf("statement %q ran with env %v, want %v", spec.Args[0], spec.Env, env)
		}
	}
}
