package cwds

import (
	"bytes"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
)

// The worker half of the launch-folder drift gate. contracts_fixtures/launch_cwds.json holds the
// rule as cases of folders in and the list out, and any implementation of the rule passes every
// case. This runner lays each case's work root out under t.TempDir() with real git and runs the
// production discovery over it — New over a real exec.OSRunner, so runnerGit and osDirs — then reads
// the answer back in surface ①'s /work-relative form and compares it with the case's. Git is
// required: a missing binary fails the run, because a drift gate that skips holds nothing.

// launchCwdsCase is one case of the shared fixture: the env's configured repo dirs and launch folder
// (env.json's `repoDirs` and `cwd`), the work root's contents, and the answer.
type launchCwdsCase struct {
	Name     string         `json:"name"`
	RepoDirs []string       `json:"repoDirs"`
	Cwd      string         `json:"cwd"`
	Work     launchCwdsWork `json:"work"`
	Want     launchCwdsWant `json:"want"`
}

// launchCwdsWork is a case's work root, laid out in field order: dirs, files, links, then repos.
// Every path is work-root-relative.
type launchCwdsWork struct {
	Dirs  []string         `json:"dirs"`
	Files []string         `json:"files"`
	Links []launchCwdsLink `json:"links"`
	Repos []launchCwdsRepo `json:"repos"`
}

// launchCwdsLink is a symbolic link at Path whose target is Target as written.
type launchCwdsLink struct {
	Path   string `json:"path"`
	Target string `json:"target"`
}

// launchCwdsRepo is a git repo at Path: Commit's files committed (none leaves the repo without a
// HEAD), then Stage's added on top. Both are relative to the repo.
type launchCwdsRepo struct {
	Path   string   `json:"path"`
	Commit []string `json:"commit"`
	Stage  []string `json:"stage"`
}

// launchCwdsWant is the answer as surface ① renders it: `cwds` is present when empty, so a decoded
// case always carries a non-nil list.
type launchCwdsWant struct {
	Cwds          []string `json:"cwds"`
	ConfiguredCwd string   `json:"configuredCwd"`
}

// loadLaunchCwdsCases reads the shared fixture (read-only; the path is relative to this package's
// dir). Anti-vacuity: an unreadable, undecodable or empty fixture is fatal, and so is a field this
// runner does not know — a misspelt key would otherwise lay out less than the case means — and a
// case without a name, a primary repo dir, a launch folder or a complete answer.
func loadLaunchCwdsCases(t *testing.T) []launchCwdsCase {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts_fixtures", "launch_cwds.json"))
	if err != nil {
		t.Fatalf("read launch-cwds fixture: %v", err)
	}
	var fixture struct {
		Notes []string         `json:"notes"`
		Cases []launchCwdsCase `json:"cases"`
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&fixture); err != nil {
		t.Fatalf("decode launch-cwds fixture: %v", err)
	}
	if len(fixture.Cases) == 0 {
		t.Fatalf("launch-cwds fixture has no cases")
	}
	names := map[string]bool{}
	for _, c := range fixture.Cases {
		if c.Name == "" || names[c.Name] {
			t.Fatalf("launch-cwds case %q is unnamed or named twice", c.Name)
		}
		names[c.Name] = true
		if len(c.RepoDirs) == 0 || c.Cwd == "" || c.Want.Cwds == nil || c.Want.ConfiguredCwd == "" {
			t.Fatalf("launch-cwds case %q needs repoDirs, cwd, want.cwds and want.configuredCwd", c.Name)
		}
		for _, p := range append(slices.Clone(c.RepoDirs), c.Cwd) {
			requireLandingPath(t, c.Name, p)
		}
	}
	return fixture.Cases
}

// requireLandingPath refuses a path config.yaml's landing-path rule refuses — blank, absolute, or
// carrying a `.` or `..` segment — which holds a case's inputs to what a composed env can carry and
// keeps its layout inside the temp work root.
func requireLandingPath(t *testing.T, caseName, p string) {
	t.Helper()
	traverses := slices.ContainsFunc(strings.Split(p, "/"), func(s string) bool { return s == "." || s == ".." })
	if strings.TrimSpace(p) == "" || strings.HasPrefix(p, "/") || traverses {
		t.Fatalf("launch-cwds case %q: %q is not a relative path without a '.' or '..' segment", caseName, p)
	}
}

// layOutWork builds a case's work root under work.
func layOutWork(t *testing.T, caseName, work string, w launchCwdsWork) {
	t.Helper()
	at := func(base, rel string) string {
		requireLandingPath(t, caseName, rel)
		return filepath.Join(base, filepath.FromSlash(rel))
	}
	for _, d := range w.Dirs {
		mkdirFixture(t, at(work, d))
	}
	for _, f := range w.Files {
		writeFixtureFile(t, at(work, f))
	}
	for _, l := range w.Links {
		p := at(work, l.Path)
		mkdirFixture(t, filepath.Dir(p))
		if err := os.Symlink(l.Target, p); err != nil {
			t.Fatalf("link %s -> %s: %v", p, l.Target, err)
		}
	}
	for _, r := range w.Repos {
		repo := at(work, r.Path)
		mkdirFixture(t, repo)
		runGit(t, repo, "init", "-q")
		if len(r.Commit) > 0 {
			addFixtureFiles(t, caseName, repo, r.Commit, at)
			runGit(t, repo, "commit", "-q", "-m", "seed")
		}
		if len(r.Stage) > 0 {
			addFixtureFiles(t, caseName, repo, r.Stage, at)
		}
	}
}

// addFixtureFiles writes each repo-relative path that is not already there — a link the case laid
// out stays a link — and adds them all, the paths read literally rather than as globs.
func addFixtureFiles(t *testing.T, caseName, repo string, paths []string, at func(base, rel string) string) {
	t.Helper()
	for _, rel := range paths {
		p := at(repo, rel)
		if _, err := os.Lstat(p); errors.Is(err, fs.ErrNotExist) {
			writeFixtureFile(t, p)
		} else if err != nil {
			t.Fatalf("launch-cwds case %q: stat %s: %v", caseName, p, err)
		}
	}
	runGit(t, repo, append([]string{"--literal-pathspecs", "add", "--"}, paths...)...)
}

func mkdirFixture(t *testing.T, dir string) {
	t.Helper()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatalf("mkdir %s: %v", dir, err)
	}
}

func writeFixtureFile(t *testing.T, p string) {
	t.Helper()
	mkdirFixture(t, filepath.Dir(p))
	if err := os.WriteFile(p, []byte("x\n"), 0o644); err != nil {
		t.Fatalf("write %s: %v", p, err)
	}
}

// asSurfaceOne reads a path the discovery rendered under a temp work root in surface ①'s form.
// workpath.Display strips only a literal `/work/` prefix, so under t.TempDir() the answer comes back
// absolute: the work root itself stands for `/work`, and a path beneath it is read relative to it.
func asSurfaceOne(work, p string) string {
	if p == work {
		return "/work"
	}
	if rest, ok := strings.CutPrefix(p, work+string(filepath.Separator)); ok {
		return rest
	}
	return p
}

func TestLaunchCwdsFixture(t *testing.T) {
	if _, err := exec.LookPath("git"); err != nil {
		t.Fatalf("the launch-cwds fixture runs real git, and a drift gate that skips holds nothing: %v", err)
	}
	// The code under test runs git with this process's environment, so the host's git config is kept
	// out of it as well as out of the layout: git's defaults are what the fixture's answers assume.
	t.Setenv("GIT_CONFIG_GLOBAL", os.DevNull)
	t.Setenv("GIT_CONFIG_SYSTEM", os.DevNull)

	for _, c := range loadLaunchCwdsCases(t) {
		t.Run(c.Name, func(t *testing.T) {
			work := t.TempDir()
			// Nothing above the work root is a repo, as in the pod, wherever the temp dir sits.
			t.Setenv("GIT_CEILING_DIRECTORIES", filepath.Dir(work))
			layOutWork(t, c.Name, work, c.Work)

			cfg := &config.Config{WorkRoot: work, Env: contracts.WorkerEnvConfig{RepoDirs: c.RepoDirs, Cwd: c.Cwd}}
			resp := New(cfg, wexec.OSRunner{}).Cwds()

			got := launchCwdsWant{Cwds: make([]string, 0, len(resp.Cwds)), ConfiguredCwd: asSurfaceOne(work, resp.ConfiguredCwd)}
			for _, cwd := range resp.Cwds {
				got.Cwds = append(got.Cwds, asSurfaceOne(work, cwd))
			}
			if !reflect.DeepEqual(got, c.Want) {
				t.Errorf("answer:\n  cwds          %q\n  configuredCwd %q\nwant:\n  cwds          %q\n  configuredCwd %q",
					got.Cwds, got.ConfiguredCwd, c.Want.Cwds, c.Want.ConfiguredCwd)
			}
		})
	}
}
