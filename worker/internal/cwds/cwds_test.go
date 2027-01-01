package cwds

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"sync"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/workpath"
)

// fakeGit is a scripted gitSeam with INDEPENDENT per-method call counters so the WK-02 cache
// assertions can count `git ls-files` (ListTracked) invocations separately from the cheap HEAD
// reads (HeadRev). Per root it serves a sequence of HeadRev returns (heads) — each call advances
// the index, the last value sticking — and a fixed ListTracked return (files). A root absent from
// heads errors its HeadRev (a missing / non-git root). Safe for concurrent use (the -race test).
type fakeGit struct {
	mu sync.Mutex

	heads map[string][]string // per-root HEAD sequence (consumed per HeadRev call)
	files map[string][]string // per-root ls-files output

	headIdx      map[string]int
	headCalls    map[string]int
	lsFilesCalls map[string]int
}

func newFakeGit() *fakeGit {
	return &fakeGit{
		heads:        map[string][]string{},
		files:        map[string][]string{},
		headIdx:      map[string]int{},
		headCalls:    map[string]int{},
		lsFilesCalls: map[string]int{},
	}
}

func (g *fakeGit) HeadRev(root string) (string, error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.headCalls[root]++
	seq, ok := g.heads[root]
	if !ok || len(seq) == 0 {
		return "", fmt.Errorf("not a git repository: %s", root)
	}
	i := g.headIdx[root]
	if i >= len(seq) {
		i = len(seq) - 1 // the last scripted head sticks for further calls
	}
	g.headIdx[root] = g.headIdx[root] + 1
	return seq[i], nil
}

func (g *fakeGit) ListTracked(root string) ([]string, error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.lsFilesCalls[root]++
	files, ok := g.files[root]
	if !ok {
		return nil, fmt.Errorf("ls-files failed: %s", root)
	}
	out := make([]string, len(files))
	copy(out, files)
	return out, nil
}

// fakeDirs is a scripted dirSeam: a work-root -> subdirectory-name listing. A root absent from the
// map lists nothing (an empty work root), so `fakeDirs{}` reads as "no discovered extras". The
// listings are deliberately not pre-sorted in the ordering tests — sorting is the Discoverer's job.
type fakeDirs map[string][]string

func (d fakeDirs) ListDirs(root string) ([]string, error) {
	return d[root], nil
}

// failRunner is a wexec.Runner that fails every command, so a Discoverer built by the production
// New() discovers nothing without touching git.
type failRunner struct{}

func (failRunner) Run(wexec.Spec) (string, error) { return "", fmt.Errorf("no git here") }

// errDirs is a dirSeam whose listing always fails: an unreadable / missing work root.
type errDirs struct{}

func (errDirs) ListDirs(root string) ([]string, error) {
	return nil, fmt.Errorf("read work root: %s", root)
}

func (g *fakeGit) headCount(root string) int {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.headCalls[root]
}

func (g *fakeGit) lsFilesCount(root string) int {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.lsFilesCalls[root]
}

// TS-01-01 (WK-01): candidates are ordered each root's in turn (repoDirs order) and within a root
// in `git ls-files` order.
func TestDiscover_OrdersAcrossRootsThenLsFilesOrder(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/primary"] = []string{"a"}
	g.files["/work/primary"] = []string{"CLAUDE.md", "docs/CLAUDE.md"}
	g.heads["/work/extra1"] = []string{"b"}
	g.files["/work/extra1"] = []string{"CLAUDE.md"}

	d := newWith("/work", "/work", []string{"primary", "extra1"}, g, fakeDirs{})
	got := d.Discover()
	want := []string{"primary", "primary/docs", "extra1"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("Discover() = %v, want %v", got, want)
	}
}

// TS-01-02 (WK-01): candidates render /work-relative — the CONTAINING folder, not the file.
func TestDiscover_RendersWorkRelative(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/DesignAssistant"] = []string{"a"}
	g.files["/work/DesignAssistant"] = []string{"CLAUDE.md", "docs/CLAUDE.md"}

	d := newWith("/work", "/work", []string{"DesignAssistant"}, g, fakeDirs{})
	got := d.Discover()
	want := []string{"DesignAssistant", "DesignAssistant/docs"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("Discover() = %v, want %v", got, want)
	}
}

// TS-07-01 (slice 188): Cwds() carries the env's CONFIGURED launch folder beside the candidates,
// rendered through the same /work-relative rule they are — so a consumer compares the two as plain
// strings — and whether or not it is among them.
func TestCwds_CarriesConfiguredCwd_InCandidateDisplayForm(t *testing.T) {
	cases := []struct {
		name      string
		launchCwd string
		want      string
	}{
		{"among the candidates", "/work/Repo/docs", "Repo/docs"},
		{"not among the candidates", "/work/Elsewhere", "Elsewhere"},
		{"outside /work renders verbatim", "/home/me", "/home/me"},
		{"the work root itself renders verbatim", "/work", "/work"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			g := newFakeGit()
			g.heads["/work/Repo"] = []string{"a"}
			g.files["/work/Repo"] = []string{"docs/CLAUDE.md"}

			resp := newWith("/work", c.launchCwd, []string{"Repo"}, g, fakeDirs{}).Cwds()
			if resp.ConfiguredCwd != c.want {
				t.Errorf("ConfiguredCwd = %q, want %q", resp.ConfiguredCwd, c.want)
			}
			if !reflect.DeepEqual(resp.Cwds, []string{"Repo/docs"}) {
				t.Errorf("Cwds = %v, want [Repo/docs] (the configured folder must not join the candidates)", resp.Cwds)
			}
		})
	}
}

// TS-07-02 (slice 188): an EMPTY discovery still carries the configured folder — the response is
// never the bare candidate list, so a consumer that finds no candidates still learns where a
// cwd-less start lands.
func TestCwds_EmptyDiscovery_StillCarriesConfiguredCwd(t *testing.T) {
	resp := newWith("/work", "/work/proj", nil, newFakeGit(), fakeDirs{}).Cwds()
	if len(resp.Cwds) != 0 {
		t.Fatalf("Cwds = %v, want empty", resp.Cwds)
	}
	if resp.ConfiguredCwd != "proj" {
		t.Errorf("ConfiguredCwd = %q, want \"proj\"", resp.ConfiguredCwd)
	}
}

// TS-07-03 (slice 188): the PRODUCTION constructor feeds config.LaunchCwd() — the env's cwd joined
// onto the work root through the single launch-cwd rule (D091) — and not the work root nor the raw
// env.cwd. The runner fails every command, so the assertion is about the configured folder alone.
func TestNew_ConfiguredCwdIsTheConfigLaunchCwd(t *testing.T) {
	work := t.TempDir()
	cases := []struct {
		name   string
		envCwd string
		want   string
	}{
		{"relative env cwd joins the work root", "proj", filepath.Join(work, "proj")},
		{"no env cwd defaults to the work root", "", work},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			cfg := &config.Config{WorkRoot: work, Env: contracts.WorkerEnvConfig{Cwd: c.envCwd}}
			if got := New(cfg, failRunner{}).Cwds().ConfiguredCwd; got != c.want {
				t.Errorf("ConfiguredCwd = %q, want %q", got, c.want)
			}
		})
	}
}

// TS-01-03 (WK-01): only an EXACT-basename CLAUDE.md (case-sensitive) is a candidate; wrong-case /
// non-exact basenames are ignored (untracked files never appear — ls-files lists tracked only).
func TestDiscover_TrackedOnly_MatchesBasenameClaudeMD(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/Repo"] = []string{"a"}
	g.files["/work/Repo"] = []string{
		"CLAUDE.md",
		"docs/CLAUDE.md",
		"src/claude.md",     // wrong case
		"src/CLAUDE.md.bak", // not the basename
		"notes/MYCLAUDE.md", // not the basename
	}

	d := newWith("/work", "/work", []string{"Repo"}, g, fakeDirs{})
	got := d.Discover()
	want := []string{"Repo", "Repo/docs"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("Discover() = %v, want %v", got, want)
	}
}

// TS-01-04 (WK-01): nil/empty RepoDirs over an EMPTY work root -> a non-nil empty list and NO git
// invoked (there is nothing to scan).
func TestDiscover_EmptyRepoDirsEmptyWorkRoot_EmptyList(t *testing.T) {
	g := newFakeGit()
	for _, repoDirs := range [][]string{nil, {}} {
		d := newWith("/work", "/work", repoDirs, g, fakeDirs{})
		got := d.Discover()
		if got == nil {
			t.Fatalf("Discover() = nil, want a non-nil empty slice")
		}
		if len(got) != 0 {
			t.Errorf("Discover() = %v, want empty", got)
		}
	}
	if len(g.headCalls) != 0 || len(g.lsFilesCalls) != 0 {
		t.Errorf("git was invoked for empty RepoDirs: heads=%v lsFiles=%v", g.headCalls, g.lsFilesCalls)
	}
}

// TS-01-05 (WK-03): a missing / non-git root contributes nothing and does NOT error the whole
// discovery; only the good root's candidates come back.
func TestDiscover_MissingOrNonGitRoot_ContributesNothing_NoError(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/good"] = []string{"a"}
	g.files["/work/good"] = []string{"CLAUDE.md"}
	// "/work/missing" and "/work/nonGit" are absent from g.heads -> HeadRev errors.

	d := newWith("/work", "/work", []string{"good", "missing", "nonGit"}, g, fakeDirs{})
	got := d.Discover()
	want := []string{"good"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("Discover() = %v, want %v", got, want)
	}

	// An all-bad env yields an empty (non-nil) list.
	allBad := newWith("/work", "/work", []string{"missing", "nonGit"}, g, fakeDirs{})
	if got := allBad.Discover(); got == nil || len(got) != 0 {
		t.Errorf("all-bad Discover() = %v, want empty non-nil", got)
	}
}

// TS-01-06 (WK-03): a valid git root with no tracked CLAUDE.md contributes nothing; all-barren ->
// empty.
func TestDiscover_RootWithNoTrackedClaudeMD_ContributesNothing(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/barren"] = []string{"a"}
	g.files["/work/barren"] = []string{"README.md", "src/main.go"}

	d := newWith("/work", "/work", []string{"barren"}, g, fakeDirs{})
	if got := d.Discover(); got == nil || len(got) != 0 {
		t.Errorf("Discover() = %v, want empty non-nil", got)
	}
}

// A root-level CLAUDE.md (path.Dir == ".") renders as the repo-dir name itself.
func TestDiscover_RootLevelClaudeMD_RendersRepoDirName(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/Repo"] = []string{"a"}
	g.files["/work/Repo"] = []string{"CLAUDE.md"}

	d := newWith("/work", "/work", []string{"Repo"}, g, fakeDirs{})
	got := d.Discover()
	want := []string{"Repo"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("Discover() = %v, want %v", got, want)
	}
}

// Plan-review minor #1: a repoDirs entry that is ABSOLUTE and/or contains ".." routes through
// config.ResolveLaunchCwd (the same single rule the rest of the worker uses), so it is not
// mis-rooted. An absolute entry is the seam's verbatim key; a "../" entry joins onto the work root
// exactly once (cleaned). The fake is keyed on the resolved root, proving the join went through the
// shared rule.
func TestDiscover_AbsoluteOrDotDotRepoDir_RoutesThroughResolveLaunchCwd(t *testing.T) {
	g := newFakeGit()
	// Absolute entry -> used verbatim as the root.
	g.heads["/srv/checkout"] = []string{"a"}
	g.files["/srv/checkout"] = []string{"CLAUDE.md"}
	// "../sibling" off /work/sub -> filepath.Join cleans to /work/sibling.
	g.heads["/work/sibling"] = []string{"b"}
	g.files["/work/sibling"] = []string{"CLAUDE.md"}

	d := newWith("/work/sub", "/work/sub", []string{"/srv/checkout", "../sibling"}, g, fakeDirs{})
	got := d.Discover()
	want := []string{"/srv/checkout", "sibling"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("Discover() = %v, want %v", got, want)
	}
}

// The discovered repos follow the manifest ones: the manifest half keeps its configured order
// (primary first, then the config.yaml extras — deliberately NOT alphabetical here), the discovered
// extras are sorted by directory name however the listing came back, and junk under the work root
// contributes nothing without ever being ls-files'd.
func TestDiscover_DiscoveredReposFollowManifest_SortedByName(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/primary"] = []string{"a"}
	g.files["/work/primary"] = []string{"CLAUDE.md", "docs/CLAUDE.md"}
	g.heads["/work/extra1"] = []string{"b"}
	g.files["/work/extra1"] = []string{"CLAUDE.md"}
	g.heads["/work/zeta"] = []string{"c"}
	g.files["/work/zeta"] = []string{"CLAUDE.md"}
	g.heads["/work/alpha"] = []string{"d"}
	g.files["/work/alpha"] = []string{"CLAUDE.md", "sub/CLAUDE.md"}
	// "/work/junk" is a plain directory, absent from g.heads -> HeadRev errors.

	dirs := fakeDirs{"/work": {"zeta", "junk", "primary", "alpha", "extra1"}}
	d := newWith("/work", "/work", []string{"primary", "extra1"}, g, dirs)

	got := d.Discover()
	want := []string{"primary", "primary/docs", "extra1", "alpha", "alpha/sub", "zeta"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("Discover() = %v, want %v", got, want)
	}
	if c := g.lsFilesCount("/work/junk"); c != 0 {
		t.Errorf("junk ListTracked count = %d, want 0 (a non-git dir is never scanned)", c)
	}
}

// The discovered half is ordered case-insensitively, with digit runs read as numbers: `aRepo` sorts
// before `Zed` and `env2` before `env10`, which byte order (the old sort.Strings) gets wrong both
// ways.
func TestDiscover_DiscoveredReposSortCaseInsensitivelyAndNaturally(t *testing.T) {
	g := newFakeGit()
	for i, name := range []string{"Zed", "env10", "aRepo", "env2"} {
		g.heads["/work/"+name] = []string{fmt.Sprintf("head-%d", i)}
		g.files["/work/"+name] = []string{"CLAUDE.md"}
	}

	d := newWith("/work", "/work", nil, g, fakeDirs{"/work": {"Zed", "env10", "aRepo", "env2"}})
	got := d.Discover()
	want := []string{"aRepo", "env2", "env10", "Zed"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("Discover() = %v, want %v", got, want)
	}
}

// The comparison itself: case folding, numeric digit runs, prefixes before their extensions, and a
// total order on names that differ only in case (so the listing never depends on the seam's order).
func TestCompareNames_SortsCaseInsensitivelyAndNaturally(t *testing.T) {
	names := []string{"Zed", "repo", "img7", "env10", "Env3", "aRepo", "img007", "env", "Repo", "env2"}
	want := []string{"aRepo", "env", "env2", "Env3", "env10", "img007", "img7", "Repo", "repo", "Zed"}

	for _, listing := range [][]string{names, slices.Clone(want)} {
		got := slices.Clone(listing)
		slices.SortFunc(got, compareNames)
		if !reflect.DeepEqual(got, want) {
			t.Errorf("sorted %v = %v, want %v", listing, got, want)
		}
	}
}

// A repo named in RepoDirs is a manifest repo, never also a discovered extra: it appears ONCE, in
// its manifest position. The dedup keys on the RESOLVED root, so an absolute manifest entry naming
// the same directory as a work-root child still collapses.
func TestDiscover_ManifestRepoNeverAlsoDiscovered(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/Repo"] = []string{"a"}
	g.files["/work/Repo"] = []string{"CLAUDE.md"}
	g.heads["/work/other"] = []string{"b"}
	g.files["/work/other"] = []string{"CLAUDE.md"}

	dirs := fakeDirs{"/work": {"other", "Repo"}}
	want := []string{"Repo", "other"}

	for _, repoDirs := range [][]string{{"Repo"}, {"/work/Repo"}} {
		d := newWith("/work", "/work", repoDirs, g, dirs)
		if got := d.Discover(); !reflect.DeepEqual(got, want) {
			t.Errorf("Discover() with repoDirs %v = %v, want %v", repoDirs, got, want)
		}
	}
}

// With no manifest repo dirs at all the work root is still scanned — the candidate list is no longer
// "whatever the manifest declared".
func TestDiscover_NoRepoDirs_StillDiscoversUnderWorkRoot(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/solo"] = []string{"a"}
	g.files["/work/solo"] = []string{"CLAUDE.md"}

	d := newWith("/work", "/work", nil, g, fakeDirs{"/work": {"solo"}})
	got := d.Discover()
	want := []string{"solo"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("Discover() = %v, want %v", got, want)
	}
}

// The headline case: a repo created inside a RUNNING pod (git init + a tracked CLAUDE.md) appears on
// the next discovery, with no reconstruction of the Discoverer.
func TestDiscover_RepoCreatedAfterConstruction_AppearsOnNextDiscovery(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/Repo"] = []string{"a"}
	g.files["/work/Repo"] = []string{"CLAUDE.md"}
	dirs := fakeDirs{"/work": {"Repo"}}

	d := newWith("/work", "/work", []string{"Repo"}, g, dirs)
	if got := d.Discover(); !reflect.DeepEqual(got, []string{"Repo"}) {
		t.Fatalf("first Discover() = %v, want [Repo]", got)
	}

	// The operator clones /work/test into the live pod.
	g.mu.Lock()
	g.heads["/work/test"] = []string{"b"}
	g.files["/work/test"] = []string{"CLAUDE.md"}
	g.mu.Unlock()
	dirs["/work"] = []string{"Repo", "test"}

	got := d.Discover()
	want := []string{"Repo", "test"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("second Discover() = %v, want %v", got, want)
	}
}

// An unreadable / missing work root contributes no extras and never errors the scan — the manifest
// repos still come back.
func TestDiscover_UnreadableWorkRoot_ManifestReposSurvive(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/Repo"] = []string{"a"}
	g.files["/work/Repo"] = []string{"CLAUDE.md"}

	d := newWith("/work", "/work", []string{"Repo"}, g, errDirs{})
	got := d.Discover()
	want := []string{"Repo"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("Discover() = %v, want %v", got, want)
	}
}

// The dirSeam contract is "the names in ANY order", which leaves an implementation free to hand back
// a slice it still owns: Discover sorts a copy and leaves the seam's own listing untouched.
func TestDiscover_DoesNotReorderTheDirSeamListing(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/zeta"] = []string{"a"}
	g.files["/work/zeta"] = []string{"CLAUDE.md"}
	g.heads["/work/alpha"] = []string{"b"}
	g.files["/work/alpha"] = []string{"CLAUDE.md"}

	dirs := fakeDirs{"/work": {"zeta", "alpha"}}
	d := newWith("/work", "/work", nil, g, dirs)

	if got, want := d.Discover(), []string{"alpha", "zeta"}; !reflect.DeepEqual(got, want) {
		t.Fatalf("Discover() = %v, want %v", got, want)
	}
	if got, want := dirs["/work"], []string{"zeta", "alpha"}; !reflect.DeepEqual(got, want) {
		t.Errorf("dirSeam listing after Discover() = %v, want the unmodified %v", got, want)
	}
}

// TS-02-01 (WK-02): an UNCHANGED HEAD reuses the cached candidate list — ListTracked runs EXACTLY
// ONCE across two discoveries (cache hit on the second) while HeadRev runs on both.
func TestCache_UnchangedHead_SkipsLsFilesRescan(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/Repo"] = []string{"sha-A"} // same head sticks across calls
	g.files["/work/Repo"] = []string{"CLAUDE.md", "docs/CLAUDE.md"}

	d := newWith("/work", "/work", []string{"Repo"}, g, fakeDirs{})
	first := d.Discover()
	second := d.Discover()

	if !reflect.DeepEqual(first, second) {
		t.Errorf("results differ: first=%v second=%v", first, second)
	}
	if c := g.lsFilesCount("/work/Repo"); c != 1 {
		t.Errorf("ListTracked count = %d, want exactly 1 (cache hit on the second discovery)", c)
	}
	if c := g.headCount("/work/Repo"); c != 2 {
		t.Errorf("HeadRev count = %d, want 2 (cheap re-read on both discoveries)", c)
	}
}

// TS-02-02 (WK-02): a MOVED HEAD re-scans — ListTracked runs TWICE and the refreshed candidate list
// is returned.
func TestCache_MovedHead_RescansAndRefreshes(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/Repo"] = []string{"sha-A", "sha-B"} // a Sync moved HEAD between calls
	g.files["/work/Repo"] = []string{"CLAUDE.md"}

	d := newWith("/work", "/work", []string{"Repo"}, g, fakeDirs{})
	_ = d.Discover()

	// The files set changes after the move (simulating a pulled-in nested CLAUDE.md).
	g.mu.Lock()
	g.files["/work/Repo"] = []string{"CLAUDE.md", "tooling/CLAUDE.md"}
	g.mu.Unlock()

	second := d.Discover()

	if c := g.lsFilesCount("/work/Repo"); c != 2 {
		t.Errorf("ListTracked count = %d, want 2 (re-scan on the moved HEAD)", c)
	}
	want := []string{"Repo", "Repo/tooling"}
	if !reflect.DeepEqual(second, want) {
		t.Errorf("second Discover() = %v, want the refreshed %v", second, want)
	}
}

// TS-02-03 (WK-02): folders cache INDEPENDENTLY — A's HEAD is unchanged (ls-files once) while B's
// HEAD moves (ls-files twice).
func TestCache_FoldersCachedIndependently(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/A"] = []string{"a"} // unchanged
	g.files["/work/A"] = []string{"CLAUDE.md"}
	g.heads["/work/B"] = []string{"b1", "b2"} // moves
	g.files["/work/B"] = []string{"CLAUDE.md"}

	d := newWith("/work", "/work", []string{"A", "B"}, g, fakeDirs{})
	_ = d.Discover()
	_ = d.Discover()

	if c := g.lsFilesCount("/work/A"); c != 1 {
		t.Errorf("A ListTracked count = %d, want 1 (cached)", c)
	}
	if c := g.lsFilesCount("/work/B"); c != 2 {
		t.Errorf("B ListTracked count = %d, want 2 (re-scanned)", c)
	}
}

// TS-02-04 (WK-02/WK-03): a non-git root is NOT cached — HeadRev is attempted on BOTH calls and
// ListTracked is never called for it.
func TestCache_NonGitRootNotCached_RecheckedCheaplyEachCall(t *testing.T) {
	g := newFakeGit()
	// "/work/nope" is absent from g.heads -> HeadRev errors on every call.

	d := newWith("/work", "/work", []string{"nope"}, g, fakeDirs{})
	_ = d.Discover()
	_ = d.Discover()

	if c := g.headCount("/work/nope"); c != 2 {
		t.Errorf("HeadRev count = %d, want 2 (re-checked cheaply each call, not cached)", c)
	}
	if c := g.lsFilesCount("/work/nope"); c != 0 {
		t.Errorf("ListTracked count = %d, want 0 (never scanned a non-git root)", c)
	}
}

// A DISCOVERED repo caches exactly like a manifest one (unchanged HEAD -> no ls-files re-scan),
// while junk under the work root is re-checked cheaply on every call and never scanned.
func TestCache_DiscoveredRepoCachesLikeManifestRepo(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/found"] = []string{"a"} // same head sticks across calls
	g.files["/work/found"] = []string{"CLAUDE.md"}
	// "/work/junk" is absent from g.heads -> HeadRev errors on every call.

	d := newWith("/work", "/work", nil, g, fakeDirs{"/work": {"found", "junk"}})
	_ = d.Discover()
	_ = d.Discover()

	if c := g.lsFilesCount("/work/found"); c != 1 {
		t.Errorf("found ListTracked count = %d, want exactly 1 (cache hit on the second discovery)", c)
	}
	if c := g.headCount("/work/junk"); c != 2 {
		t.Errorf("junk HeadRev count = %d, want 2 (re-checked cheaply each call, not cached)", c)
	}
	if c := g.lsFilesCount("/work/junk"); c != 0 {
		t.Errorf("junk ListTracked count = %d, want 0", c)
	}
}

// TS-02-05 (WK-02): concurrent Discover() on one instance is race-safe (the mutex protects the
// cache map). Run under `go test -race`.
func TestCache_ConcurrentDiscover_RaceSafe(t *testing.T) {
	g := newFakeGit()
	g.heads["/work/A"] = []string{"a"}
	g.files["/work/A"] = []string{"CLAUDE.md", "docs/CLAUDE.md"}
	g.heads["/work/B"] = []string{"b"}
	g.files["/work/B"] = []string{"CLAUDE.md"}

	d := newWith("/work", "/work", []string{"A", "B"}, g, fakeDirs{})
	want := []string{"A", "A/docs", "B"}

	var wg sync.WaitGroup
	for i := 0; i < 16; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if got := d.Discover(); !reflect.DeepEqual(got, want) {
				t.Errorf("concurrent Discover() = %v, want %v", got, want)
			}
		}()
	}
	wg.Wait()
}

// runGit runs `git <args...>` in dir via the real binary, failing the test on any error. It carries
// an explicit committer identity in the env so the commit works without a host git config.
func runGit(t *testing.T, dir string, args ...string) {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(),
		"GIT_AUTHOR_NAME=test", "GIT_AUTHOR_EMAIL=test@example.com",
		"GIT_COMMITTER_NAME=test", "GIT_COMMITTER_EMAIL=test@example.com",
		"GIT_CONFIG_GLOBAL=/dev/null", "GIT_CONFIG_SYSTEM=/dev/null",
	)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("git %v in %s: %v\n%s", args, dir, err, out)
	}
}

// End-to-end (WK-01/WK-02): drive the PRODUCTION runnerGit over a real exec.OSRunner against a
// t.TempDir() git repo (no fake) so the real wire is exercised — HeadRev trimming, ListTracked
// newline-splitting incl. the trailing-empty-line filter, and the `git -C <root>` invocation. A
// root-level and a nested tracked CLAUDE.md (plus an untracked one and a non-CLAUDE file that must
// not match) prove the basename filter and the tracked-only rule over real `git ls-files`.
func TestDiscover_RealGit_EndToEnd(t *testing.T) {
	if _, err := exec.LookPath("git"); err != nil {
		t.Skip("git binary unavailable on the build host")
	}

	work := t.TempDir()
	repo := filepath.Join(work, "Repo")
	for _, dir := range []string{"docs", "untracked"} {
		if err := os.MkdirAll(filepath.Join(repo, dir), 0o755); err != nil {
			t.Fatalf("mkdir %s: %v", dir, err)
		}
	}
	for _, p := range []string{
		filepath.Join(repo, "CLAUDE.md"),              // root-level tracked     -> the repo root
		filepath.Join(repo, "docs", "CLAUDE.md"),      // nested tracked         -> <repo>/docs
		filepath.Join(repo, "README.md"),              // tracked, wrong basename -> ignored
		filepath.Join(repo, "untracked", "CLAUDE.md"), // written but NOT added  -> ignored (tracked-only)
	} {
		if err := os.WriteFile(p, []byte("x\n"), 0o644); err != nil {
			t.Fatalf("write %s: %v", p, err)
		}
	}

	runGit(t, repo, "init", "-q")
	runGit(t, repo, "add", "CLAUDE.md", "docs/CLAUDE.md", "README.md") // untracked/CLAUDE.md NOT added
	runGit(t, repo, "commit", "-q", "-m", "seed")

	// Construct the Discoverer via the production path: the real runnerGit over a real OSRunner. The
	// expected render goes through the SAME workpath.Display rule the code uses — t.TempDir() is not
	// under /work, so the candidates render as the absolute folder verbatim; what this test pins is
	// the real wire (HeadRev trim, ls-files split + trailing-empty-line filter, `git -C <root>`, the
	// exact-basename + tracked-only filter, and the HEAD cache), not the /work-prefix stripping
	// (covered by the workpath unit tests).
	d := newWith(work, work, []string{"Repo"}, runnerGit{runner: wexec.OSRunner{}}, osDirs{})
	want := []string{workpath.Display(repo), workpath.Display(filepath.Join(repo, "docs"))}

	got := d.Discover()
	if !reflect.DeepEqual(got, want) {
		t.Errorf("real-git Discover() = %v, want %v", got, want)
	}

	// A second call hits the per-folder HEAD cache (unchanged HEAD) and returns the same list.
	if again := d.Discover(); !reflect.DeepEqual(again, want) {
		t.Errorf("second real-git Discover() = %v, want %v", again, want)
	}
}

// seedRepo makes dir a real git repo whose listed files are written and committed (paths are
// slash-separated, relative to the repo root).
func seedRepo(t *testing.T, dir string, files ...string) {
	t.Helper()
	for _, f := range files {
		p := filepath.Join(dir, filepath.FromSlash(f))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatalf("mkdir for %s: %v", p, err)
		}
		if err := os.WriteFile(p, []byte("x\n"), 0o644); err != nil {
			t.Fatalf("write %s: %v", p, err)
		}
	}
	runGit(t, dir, "init", "-q")
	runGit(t, dir, "add", ".")
	runGit(t, dir, "commit", "-q", "-m", "seed")
}

// End-to-end over the PRODUCTION osDirs seam: a real work root holding a declared repo, an
// undeclared one, a non-git junk directory (carrying a CLAUDE.md that must not count) and a plain
// file. The undeclared repo is discovered and lands after the declared one; the junk directory and
// the file contribute nothing.
func TestDiscover_RealGit_DiscoversUndeclaredRepo(t *testing.T) {
	if _, err := exec.LookPath("git"); err != nil {
		t.Skip("git binary unavailable on the build host")
	}

	work := t.TempDir()
	declared := filepath.Join(work, "Declared")
	adhoc := filepath.Join(work, "Adhoc")
	junk := filepath.Join(work, "junk")

	if err := os.MkdirAll(junk, 0o755); err != nil {
		t.Fatalf("mkdir junk: %v", err)
	}
	if err := os.WriteFile(filepath.Join(junk, "CLAUDE.md"), []byte("x\n"), 0o644); err != nil {
		t.Fatalf("write junk CLAUDE.md: %v", err)
	}
	if err := os.WriteFile(filepath.Join(work, "notes.md"), []byte("x\n"), 0o644); err != nil {
		t.Fatalf("write notes.md: %v", err)
	}
	seedRepo(t, declared, "CLAUDE.md")
	seedRepo(t, adhoc, "CLAUDE.md", "docs/CLAUDE.md")

	d := newWith(work, work, []string{"Declared"}, runnerGit{runner: wexec.OSRunner{}}, osDirs{})
	want := []string{
		workpath.Display(declared),
		workpath.Display(adhoc),
		workpath.Display(filepath.Join(adhoc, "docs")),
	}

	if got := d.Discover(); !reflect.DeepEqual(got, want) {
		t.Errorf("real-git Discover() = %v, want %v", got, want)
	}
}
