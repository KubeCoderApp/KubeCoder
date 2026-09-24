package projects

import (
	"errors"
	"fmt"
	"io"
	"strings"
	"testing"

	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/projectcli"
)

// fakeRunner is a scripted wexec.Runner: it records every Spec and returns the scripted output plus a
// non-nil error for a statement listed in fails (a non-zero exit), matching OSRunner's contract.
type fakeRunner struct {
	outputs map[string]string
	fails   map[string]bool
	calls   []wexec.Spec
}

func (f *fakeRunner) Run(spec wexec.Spec) (string, error) {
	f.calls = append(f.calls, spec)
	stmt := spec.Args[0]
	out := f.outputs[stmt]
	if f.fails[stmt] {
		return out, fmt.Errorf("command failed: %s", stmt)
	}
	return out, nil
}

// serviceWith builds a Service over a fake byte-source map (keyed by resolved repo root) and the
// given runner — no real filesystem, no real subprocesses. workRoot is fixed to /work.
func serviceWith(repoDirs []string, sources map[string]string, runner wexec.Runner) *Service {
	depsFor := func(root string, out, errW io.Writer) projectcli.Deps {
		return projectcli.Deps{
			Source: func() ([]byte, bool) {
				raw, ok := sources[root]
				if !ok {
					return nil, false
				}
				return []byte(raw), true
			},
			Runner: runner,
			Pwd:    root,
			Out:    out,
			Err:    errW,
		}
	}
	return newWith("/work", repoDirs, depsFor)
}

func ptr(s string) *string { return &s }

// --- List --------------------------------------------------------------------

func TestList_TwoRepos_MergedRowsInOrder(t *testing.T) {
	sources := map[string]string{
		"/work/RepoA": `
projects:
  root:
    description: A root
    build: echo a
  backend:
    test: echo t
`,
		"/work/RepoB": `
projects:
  root:
    description: B root
`,
	}
	s := serviceWith([]string{"RepoA", "RepoB"}, sources, &fakeRunner{})
	resp, err := s.List()
	if err != nil {
		t.Fatalf("List() err = %v, want nil", err)
	}
	if len(resp.Projects) != 3 {
		t.Fatalf("rows = %d, want 3: %+v", len(resp.Projects), resp.Projects)
	}
	// Row 0: RepoA/root — repo-dir order, then file order, /work-relative cwd, description carried.
	r0 := resp.Projects[0]
	if r0.Project != "root" || r0.Repo != "RepoA" || r0.Cwd != "RepoA" {
		t.Errorf("row0 = %+v, want root/RepoA/RepoA", r0)
	}
	if r0.Description == nil || *r0.Description != "A root" {
		t.Errorf("row0 description = %v, want A root", r0.Description)
	}
	// Row 1: RepoA/backend — no description → nil; effective cwd = the same-named subfolder.
	r1 := resp.Projects[1]
	if r1.Project != "backend" || r1.Repo != "RepoA" || r1.Cwd != "RepoA/backend" {
		t.Errorf("row1 = %+v, want backend/RepoA/RepoA/backend", r1)
	}
	if r1.Description != nil {
		t.Errorf("row1 description = %v, want nil (omitted in manifest)", *r1.Description)
	}
	// Row 2: RepoB/root — the repo disambiguator separates the two same-named `root` components.
	r2 := resp.Projects[2]
	if r2.Project != "root" || r2.Repo != "RepoB" || r2.Cwd != "RepoB" {
		t.Errorf("row2 = %+v, want root/RepoB/RepoB", r2)
	}
}

func TestList_RepoWithoutManifest_ContributesNothing(t *testing.T) {
	sources := map[string]string{
		"/work/RepoA": "projects:\n  root:\n    description: A\n",
		// /work/NoManifest deliberately absent from the source map → Load returns found=false.
	}
	s := serviceWith([]string{"RepoA", "NoManifest"}, sources, &fakeRunner{})
	resp, err := s.List()
	if err != nil {
		t.Fatalf("List() err = %v, want nil (absent manifest is not an error)", err)
	}
	if len(resp.Projects) != 1 || resp.Projects[0].Repo != "RepoA" {
		t.Errorf("rows = %+v, want just RepoA's row", resp.Projects)
	}
}

func TestList_MalformedManifest_Errors(t *testing.T) {
	sources := map[string]string{
		"/work/RepoA": "projects:\n  root:\n    bogus_key: nope\n", // unknown key → strict-decode error
	}
	s := serviceWith([]string{"RepoA"}, sources, &fakeRunner{})
	_, err := s.List()
	if err == nil {
		t.Fatal("List() err = nil, want a malformed-manifest error")
	}
	if !strings.Contains(err.Error(), "RepoA") {
		t.Errorf("err = %v, want it to name the offending repo", err)
	}
}

func TestList_NoRepos_EmptyList(t *testing.T) {
	s := serviceWith(nil, nil, &fakeRunner{})
	resp, err := s.List()
	if err != nil {
		t.Fatalf("List() err = %v, want nil", err)
	}
	if len(resp.Projects) != 0 {
		t.Errorf("rows = %+v, want empty", resp.Projects)
	}
}

// --- Run ---------------------------------------------------------------------

func TestRun_Passing_OkTrue(t *testing.T) {
	sources := map[string]string{"/work/RepoA": "projects:\n  root:\n    build: echo hi\n"}
	runner := &fakeRunner{outputs: map[string]string{"echo hi": "hi\n"}}
	s := serviceWith([]string{"RepoA"}, sources, runner)

	res, err := s.Run(projectcli.VerbBuild, nil)
	if err != nil {
		t.Fatalf("Run() err = %v, want nil", err)
	}
	if !res.Ok || res.ExitCode != 0 || res.NothingRan {
		t.Errorf("res = %+v, want ok=true exitCode=0 nothingRan=false", res)
	}
	// Byte-exact: the transcript is a WIRE payload (the POST /projects/{verb} body), so it must stay
	// the no-TTY fixed-gap layout — never padded to whatever terminal width the daemon was started
	// with. The guarantee is by construction (NewDepsForRepo carries no width; see its test in
	// projectcli/seams_test.go); this pins the bytes it produces.
	if want := "root: echo hi    [  OK  ]\n"; res.Output != want {
		t.Errorf("output = %q, want exactly %q (the terse, width-independent transcript)", res.Output, want)
	}
	if len(runner.calls) != 1 || runner.calls[0].Cwd != "/work/RepoA" {
		t.Errorf("runner calls = %+v, want one at cwd /work/RepoA", runner.calls)
	}
}

func TestRun_FailingCommand_OkFalseNonzeroExit(t *testing.T) {
	sources := map[string]string{"/work/RepoA": "projects:\n  root:\n    build: make boom\n"}
	runner := &fakeRunner{
		outputs: map[string]string{"make boom": "boom output\n"},
		fails:   map[string]bool{"make boom": true},
	}
	s := serviceWith([]string{"RepoA"}, sources, runner)

	res, err := s.Run(projectcli.VerbBuild, nil)
	if err != nil {
		t.Fatalf("Run() err = %v, want nil (a failing command is a normal ok=false result)", err)
	}
	if res.Ok || res.ExitCode != 1 || res.NothingRan {
		t.Errorf("res = %+v, want ok=false exitCode=1 nothingRan=false", res)
	}
	// Byte-exact, as above: the [FAILED] status line in the fixed-gap no-TTY layout, then the failed
	// command's dump.
	if want := "root: make boom    [FAILED]\nboom output\n"; res.Output != want {
		t.Errorf("output = %q, want exactly %q (FAILED status + the failed command's dump)", res.Output, want)
	}
}

func TestRun_ProjectSelector_ScopesTheRun(t *testing.T) {
	sources := map[string]string{"/work/RepoA": `
projects:
  root:
    build: echo root
  backend:
    build: echo backend
`}
	runner := &fakeRunner{outputs: map[string]string{"echo root": "", "echo backend": ""}}
	s := serviceWith([]string{"RepoA"}, sources, runner)

	res, err := s.Run(projectcli.VerbBuild, ptr("backend"))
	if err != nil {
		t.Fatalf("Run() err = %v, want nil", err)
	}
	if !res.Ok {
		t.Errorf("res = %+v, want ok=true", res)
	}
	if len(runner.calls) != 1 || runner.calls[0].Args[0] != "echo backend" {
		t.Fatalf("runner calls = %+v, want only backend's statement", runner.calls)
	}
	if runner.calls[0].Cwd != "/work/RepoA/backend" {
		t.Errorf("cwd = %q, want /work/RepoA/backend (the component's effective cwd)", runner.calls[0].Cwd)
	}
}

func TestRun_UnknownVerb_404Sentinel(t *testing.T) {
	s := serviceWith([]string{"RepoA"}, map[string]string{"/work/RepoA": "projects:\n  root:\n    build: echo\n"}, &fakeRunner{})
	_, err := s.Run("deploy", nil)
	if !errors.Is(err, ErrUnknownVerb) {
		t.Errorf("err = %v, want ErrUnknownVerb", err)
	}
}

func TestRun_UnknownComponent_404Sentinel(t *testing.T) {
	sources := map[string]string{"/work/RepoA": "projects:\n  root:\n    build: echo\n"}
	runner := &fakeRunner{}
	s := serviceWith([]string{"RepoA"}, sources, runner)
	_, err := s.Run(projectcli.VerbBuild, ptr("nope"))
	if !errors.Is(err, ErrUnknownComponent) {
		t.Errorf("err = %v, want ErrUnknownComponent", err)
	}
	if len(runner.calls) != 0 {
		t.Errorf("runner calls = %+v, want none (unknown component errors before running)", runner.calls)
	}
}

func TestRun_MalformedManifest_Errors(t *testing.T) {
	sources := map[string]string{"/work/RepoA": "projects:\n  root:\n    bogus: x\n"}
	s := serviceWith([]string{"RepoA"}, sources, &fakeRunner{})
	_, err := s.Run(projectcli.VerbBuild, nil)
	if err == nil || errors.Is(err, ErrUnknownVerb) || errors.Is(err, ErrUnknownComponent) {
		t.Errorf("err = %v, want a plain malformed error (neither 404 sentinel)", err)
	}
}

// A selected component present in only ONE of the env's repos runs there; a repo lacking it is
// skipped (not a 404), and the component-seen check is satisfied by the repo that has it.
func TestRun_ComponentInOneRepo_SkipsOthers(t *testing.T) {
	sources := map[string]string{
		"/work/RepoA": "projects:\n  backend:\n    build: echo a-backend\n",
		"/work/RepoB": "projects:\n  root:\n    build: echo b-root\n",
	}
	runner := &fakeRunner{outputs: map[string]string{"echo b-root": ""}}
	s := serviceWith([]string{"RepoA", "RepoB"}, sources, runner)

	res, err := s.Run(projectcli.VerbBuild, ptr("root"))
	if err != nil {
		t.Fatalf("Run() err = %v, want nil", err)
	}
	if !res.Ok {
		t.Errorf("res = %+v, want ok=true", res)
	}
	if len(runner.calls) != 1 || runner.calls[0].Args[0] != "echo b-root" {
		t.Errorf("runner calls = %+v, want only RepoB's root build", runner.calls)
	}
}

// Fail-fast across repos for setup and build: the first repo whose run fails stops the fan-out; a
// later repo is not run.
func TestRun_FailFastAcrossRepos(t *testing.T) {
	for _, verb := range []string{projectcli.VerbSetup, projectcli.VerbBuild} {
		t.Run(verb, func(t *testing.T) {
			sources := map[string]string{
				"/work/RepoA": "projects:\n  root:\n    " + verb + ": fail-a\n",
				"/work/RepoB": "projects:\n  root:\n    " + verb + ": echo b\n",
			}
			runner := &fakeRunner{
				outputs: map[string]string{"fail-a": "a boom\n", "echo b": ""},
				fails:   map[string]bool{"fail-a": true},
			}
			s := serviceWith([]string{"RepoA", "RepoB"}, sources, runner)

			res, err := s.Run(verb, nil)
			if err != nil {
				t.Fatalf("Run() err = %v, want nil", err)
			}
			if res.Ok || res.ExitCode == 0 {
				t.Errorf("res = %+v, want ok=false", res)
			}
			for _, c := range runner.calls {
				if c.Args[0] == "echo b" {
					t.Errorf("RepoB ran despite RepoA failing — fan-out is not fail-fast: %+v", runner.calls)
				}
			}
		})
	}
}

// test and lint fan out over EVERY repo: a failing repo does not stop the fan-out, and the result
// carries a non-zero exit because one of them failed.
func TestRun_ContinuesAcrossReposForTestAndLint(t *testing.T) {
	for _, verb := range []string{projectcli.VerbTest, projectcli.VerbLint} {
		t.Run(verb, func(t *testing.T) {
			sources := map[string]string{
				"/work/RepoA": "projects:\n  root:\n    " + verb + ": fail-a\n",
				"/work/RepoB": "projects:\n  root:\n    " + verb + ": echo b\n",
			}
			runner := &fakeRunner{
				outputs: map[string]string{"fail-a": "a boom\n", "echo b": ""},
				fails:   map[string]bool{"fail-a": true},
			}
			s := serviceWith([]string{"RepoA", "RepoB"}, sources, runner)

			res, err := s.Run(verb, nil)
			if err != nil {
				t.Fatalf("Run() err = %v, want nil", err)
			}
			if res.Ok || res.ExitCode == 0 {
				t.Errorf("res = %+v, want ok=false (RepoA failed)", res)
			}
			ran := []string{}
			for _, c := range runner.calls {
				ran = append(ran, c.Args[0])
			}
			if len(ran) != 2 || ran[0] != "fail-a" || ran[1] != "echo b" {
				t.Errorf("ran %v, want [fail-a echo b] — a failing repo must not stop the fan-out", ran)
			}
			if !strings.Contains(res.Output, "a boom") {
				t.Errorf("output must carry the failing repo's dump; got:\n%s", res.Output)
			}
		})
	}
}

// When no repo runs anything, build, test and lint report nothing ran — exit 3, ok=false,
// nothingRan=true — whether the repos lack a manifest, carry no statement for the verb, or the
// selected component has none. The skip lines stay in the output.
func TestRun_NothingRan(t *testing.T) {
	for _, verb := range []string{projectcli.VerbBuild, projectcli.VerbTest, projectcli.VerbLint} {
		t.Run(verb, func(t *testing.T) {
			cases := []struct {
				name    string
				sources map[string]string
				project *string
				skip    string
			}{
				{"no repo has a manifest", map[string]string{}, nil, ""},
				{"no repo has statements for the verb", map[string]string{
					"/work/RepoA": "projects:\n  root:\n    setup: echo a\n",
					"/work/RepoB": "projects:\n  backend:\n    setup: echo b\n",
				}, nil, "backend: no " + verb + " statements — skipped"},
				{"the selected component has none", map[string]string{
					"/work/RepoA": "projects:\n  root:\n    setup: echo a\n  backend:\n    " + verb + ": echo b\n",
				}, ptr("root"), "root: no " + verb + " statements — skipped"},
			}
			for _, c := range cases {
				t.Run(c.name, func(t *testing.T) {
					runner := &fakeRunner{}
					s := serviceWith([]string{"RepoA", "RepoB"}, c.sources, runner)

					res, err := s.Run(verb, c.project)
					if err != nil {
						t.Fatalf("Run() err = %v, want nil (nothing ran is a normal result)", err)
					}
					if res.Ok || res.ExitCode != projectcli.ExitNothingRan || !res.NothingRan {
						t.Errorf("res = %+v, want ok=false exitCode=3 nothingRan=true", res)
					}
					if len(runner.calls) != 0 {
						t.Errorf("runner calls = %+v, want none", runner.calls)
					}
					if c.skip != "" && !strings.Contains(res.Output, c.skip) {
						t.Errorf("output must keep the skip line %q; got:\n%s", c.skip, res.Output)
					}
				})
			}
		})
	}
}

// Across repos the code comes from the repos that ran: a repo that ran nothing neither sets the code
// nor stops the fan-out — build's stop-at-first-failure walk included — so a later repo still runs
// and its pass or failure is the result.
func TestRun_MixedRepos_CodeFromReposThatRan(t *testing.T) {
	for _, verb := range []string{projectcli.VerbBuild, projectcli.VerbTest, projectcli.VerbLint} {
		t.Run(verb, func(t *testing.T) {
			for _, c := range []struct {
				name     string
				fail     bool
				wantCode int
			}{
				{"passing", false, 0},
				{"failing", true, 1},
			} {
				t.Run(c.name, func(t *testing.T) {
					sources := map[string]string{
						"/work/RepoA": "projects:\n  root:\n    setup: echo a\n",
						"/work/RepoC": "projects:\n  root:\n    " + verb + ": run-c\n",
					}
					runner := &fakeRunner{fails: map[string]bool{"run-c": c.fail}}
					s := serviceWith([]string{"RepoA", "NoManifest", "RepoC"}, sources, runner)

					res, err := s.Run(verb, nil)
					if err != nil {
						t.Fatalf("Run() err = %v, want nil", err)
					}
					if res.ExitCode != c.wantCode || res.Ok != (c.wantCode == 0) || res.NothingRan {
						t.Errorf("res = %+v, want exitCode=%d nothingRan=false", res, c.wantCode)
					}
					if len(runner.calls) != 1 || runner.calls[0].Args[0] != "run-c" {
						t.Errorf("runner calls = %+v, want RepoC's statement (the empty repos do not stop the walk)", runner.calls)
					}
					if want := "root: no " + verb + " statements — skipped"; !strings.Contains(res.Output, want) {
						t.Errorf("output must keep RepoA's skip line %q; got:\n%s", want, res.Output)
					}
				})
			}
		})
	}
}

// setup keeps its codes through the fan-out: a run with nothing to do is ok=true, exit 0, and never
// reports nothing ran.
func TestRun_SetupNothingToDo_OkTrue(t *testing.T) {
	for _, c := range []struct {
		name    string
		sources map[string]string
	}{
		{"no repo has a manifest", map[string]string{}},
		{"no repo has setup statements", map[string]string{"/work/RepoA": "projects:\n  root:\n    build: echo a\n"}},
	} {
		t.Run(c.name, func(t *testing.T) {
			s := serviceWith([]string{"RepoA", "RepoB"}, c.sources, &fakeRunner{})
			res, err := s.Run(projectcli.VerbSetup, nil)
			if err != nil {
				t.Fatalf("Run() err = %v, want nil", err)
			}
			if !res.Ok || res.ExitCode != 0 || res.NothingRan {
				t.Errorf("res = %+v, want ok=true exitCode=0 nothingRan=false", res)
			}
		})
	}
}
