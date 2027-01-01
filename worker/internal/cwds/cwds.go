// Package cwds discovers the env's launch-cwd candidates: the folders carrying a tracked
// `CLAUDE.md` across every git repo the env can see — the configured repo dirs first, then every
// other git repo sitting one level under the work root (D104). The work root is re-listed on every
// discovery, so a repo cloned into a running pod becomes a candidate without a restart. Each
// candidate is rendered `/work`-relative (D087, via internal/workpath), the form the controller's
// own list renders: the controller computes the same list off the storage share by the same rule,
// and contracts_fixtures/launch_cwds.json holds both to it. The response carries the env's
// configured launch folder beside them, in that same display form. The scan is cached PER repo
// folder, keyed by that folder's `git rev-parse HEAD`, so an unchanged HEAD reuses the cached
// candidate list without re-running the more expensive `git ls-files`, and a Sync that moves HEAD
// lazily re-scans only that folder.
//
// The cache is daemon-private in-memory state served by the localhost `GET /local/sessions/cwds`,
// whose requests may run concurrently, so the whole scan runs under a mutex.
package cwds

import (
	"cmp"
	"os"
	"path"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"unicode"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/workpath"
)

// claudeMD is the exact (case-sensitive) basename a tracked file must carry for its containing
// folder to be a launch-cwd candidate (claude.md / CLAUDE.md.bak / MYCLAUDE.md do NOT match).
const claudeMD = "CLAUDE.md"

// gitSeam is the narrow two-method git surface the Discoverer reads through. It is deliberately
// split so a test fake can count the cheap HEAD reads (HeadRev) independently of the expensive
// tracked-file scans (ListTracked) — the WK-02 cache call-count assertion.
type gitSeam interface {
	// HeadRev runs `git -C <root> rev-parse HEAD` and returns the trimmed revision; a missing dir,
	// non-git checkout, or HEAD-less repo returns an error.
	HeadRev(root string) (string, error)
	// ListTracked runs `git -C <root> ls-files` and returns the tracked paths in `ls-files` order.
	ListTracked(root string) ([]string, error)
}

// runnerGit is the production gitSeam backed by exec.Runner. It uses `git -C <root>` (rather than
// Spec.Cwd) to keep the seam pure-args.
type runnerGit struct {
	runner wexec.Runner
}

func (g runnerGit) HeadRev(root string) (string, error) {
	out, err := g.runner.Run(wexec.Spec{Args: []string{"git", "-C", root, "rev-parse", "HEAD"}})
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(out), nil
}

func (g runnerGit) ListTracked(root string) ([]string, error) {
	out, err := g.runner.Run(wexec.Spec{Args: []string{"git", "-C", root, "ls-files"}})
	if err != nil {
		return nil, err
	}
	var files []string
	for _, line := range strings.Split(out, "\n") {
		if line != "" {
			files = append(files, line)
		}
	}
	return files, nil
}

// dirSeam is the work-root listing surface: the immediate subdirectories of the work root, each of
// which may turn out to be a git repo. It is split from gitSeam so tests script a listing instead of
// depending on whatever the build host happens to have under the work root.
type dirSeam interface {
	// ListDirs returns the NAMES (not paths) of the directories directly under root, in any order;
	// an unreadable root returns an error.
	ListDirs(root string) ([]string, error)
}

// osDirs is the production dirSeam, reading the work root with os.ReadDir.
type osDirs struct{}

func (osDirs) ListDirs(root string) ([]string, error) {
	entries, err := os.ReadDir(root)
	if err != nil {
		return nil, err
	}
	names := make([]string, 0, len(entries))
	for _, e := range entries {
		if e.IsDir() {
			names = append(names, e.Name())
		}
	}
	return names, nil
}

// entry is one folder's cached scan: the HEAD it was scanned at and the already-rendered
// (/work-relative) candidate list for that folder.
type entry struct {
	head string
	cwds []string
}

// Discoverer scans the configured repo dirs plus the repos discovered under the work root for
// tracked-CLAUDE.md launch-cwd candidates and caches the result per folder, keyed by HEAD. It is
// concurrency-safe (both HTTP handlers can hit it).
type Discoverer struct {
	workRoot string
	// launchCwd is the absolute cwd a cwd-less start resolves to (cfg.LaunchCwd(), D091),
	// snapshotted at construction like repoDirs.
	launchCwd string
	repoDirs  []string // snapshot of cfg.Env.RepoDirs at construction (configured order)
	git       gitSeam
	dirs      dirSeam

	mu    sync.Mutex
	cache map[string]entry // key: absolute root path
}

// New builds a Discoverer from the resolved config, reading the work root, the env's launch cwd and
// the ordered repo dirs, and backing git on the supplied subprocess runner.
func New(cfg *config.Config, runner wexec.Runner) *Discoverer {
	return newWith(cfg.WorkRoot, cfg.LaunchCwd(), cfg.Env.RepoDirs, runnerGit{runner: runner}, osDirs{})
}

// newWith is the seam-injecting constructor the package tests use directly. launchCwd is absolute
// (config.LaunchCwd has already applied the single launch-cwd rule to it).
func newWith(workRoot, launchCwd string, repoDirs []string, git gitSeam, dirs dirSeam) *Discoverer {
	return &Discoverer{
		workRoot:  workRoot,
		launchCwd: launchCwd,
		repoDirs:  repoDirs,
		git:       git,
		dirs:      dirs,
		cache:     map[string]entry{},
	}
}

// Cwds is the public read the runtime.CwdLister seam exposes: it runs Discover and wraps the
// candidate list in the wire response, beside the env's CONFIGURED launch folder — the cwd a
// cwd-less start resolves to (config.LaunchCwd, D091), rendered through the same /work-relative rule
// (D087) as the candidates so a consumer compares the two as plain strings. The configured folder
// need not be among the candidates (a folder carries no tracked CLAUDE.md, or the manifest's cwd
// points outside every scanned root), and it is served unconditionally — the wire field carries no
// omitempty, so an empty discovery is `{"configuredCwd": "…"}`, never a bare `{}`.
func (d *Discoverer) Cwds() contracts.SessionCwdsResponse {
	return contracts.SessionCwdsResponse{
		Cwds:          d.Discover(),
		ConfiguredCwd: workpath.Display(d.launchCwd),
	}
}

// Discover returns the env's launch-cwd candidates, each repo's tracked-CLAUDE.md folders rendered
// /work-relative: the configured repo dirs first, in configured order (the primary repo, then the
// config.yaml extras), then the repos discovered under the work root sorted by directory name —
// case-insensitively, with digit runs read as numbers (compareNames) — and within any repo in
// `git ls-files` order. The work root is re-listed on every call, so a repo
// created inside a running pod becomes a candidate on the next discovery. A missing / non-git /
// HEAD-less / tracked-CLAUDE.md-less root contributes nothing and never errors the whole scan —
// which is also what makes arbitrary junk directories under the work root harmless. The whole scan
// runs under the mutex (coarse lock — the per-call git work is small and the cache hit path is
// cheap).
func (d *Discoverer) Discover() []string {
	d.mu.Lock()
	defer d.mu.Unlock()

	out := make([]string, 0)
	// Keyed on the RESOLVED root, so a repo named in RepoDirs is a manifest repo — never also a
	// discovered extra — however the manifest spelled it.
	seen := map[string]bool{}

	for _, rel := range d.repoDirs {
		// Each repo dir is joined onto the work root through the SAME single rule the rest of the
		// worker uses (config.ResolveLaunchCwd) — an absolute rel is used verbatim, a relative one
		// is joined onto the work root exactly once.
		root := config.ResolveLaunchCwd(d.workRoot, rel)
		if seen[root] {
			continue
		}
		seen[root] = true
		out = append(out, d.scan(root)...)
	}

	for _, name := range d.discovered() {
		root := filepath.Join(d.workRoot, name)
		if seen[root] {
			continue
		}
		seen[root] = true
		out = append(out, d.scan(root)...)
	}

	return out
}

// discovered lists the work root's immediate subdirectory names, sorted by compareNames — the ruled
// order of the discovered half of the candidate list. An unreadable work root contributes no extras
// and never errors the scan. The sort runs on a COPY: dirSeam promises the names "in any order",
// which leaves an implementation free to hand back a slice it still owns, and re-ordering that in
// place would mutate the caller's state.
func (d *Discoverer) discovered() []string {
	names, err := d.dirs.ListDirs(d.workRoot)
	if err != nil {
		return nil
	}
	sorted := slices.Clone(names)
	slices.SortFunc(sorted, compareNames)
	return sorted
}

// compareNames orders two directory names the way an operator reads them: case-insensitively
// (`aRepo` before `Zed`) and reading runs of ASCII digits as numbers rather than as text (`env2`
// before `env10`). Names that compare equal without being identical — a case-only difference, or
// digit runs equal through different zero-padding — fall back to a byte comparison, so the ordering
// is a total order and the listing is deterministic.
func compareNames(a, b string) int {
	ar, br := []rune(a), []rune(b)
	i, j := 0, 0
	for i < len(ar) && j < len(br) {
		if isASCIIDigit(ar[i]) && isASCIIDigit(br[j]) {
			ai, bj := i, j
			for i < len(ar) && isASCIIDigit(ar[i]) {
				i++
			}
			for j < len(br) && isASCIIDigit(br[j]) {
				j++
			}
			if c := compareDigitRuns(ar[ai:i], br[bj:j]); c != 0 {
				return c
			}
			continue
		}
		x, y := unicode.ToLower(ar[i]), unicode.ToLower(br[j])
		if x != y {
			return cmp.Compare(x, y)
		}
		i++
		j++
	}
	// One of them ran out: the shorter remainder sorts first (a name is a prefix of the other), and
	// two that ran out together break on bytes — a case-only difference, or digit runs that
	// compared equal through different zero-padding (`img007` before `img7`).
	if c := cmp.Compare(len(ar)-i, len(br)-j); c != 0 {
		return c
	}
	return cmp.Compare(a, b)
}

// compareDigitRuns compares two runs of ASCII digits as numbers: leading zeros carry no value, so
// after trimming them the shorter run is the smaller number and equal-length runs compare digit by
// digit.
func compareDigitRuns(a, b []rune) int {
	a, b = trimLeadingZeros(a), trimLeadingZeros(b)
	if c := cmp.Compare(len(a), len(b)); c != 0 {
		return c
	}
	return slices.Compare(a, b)
}

// trimLeadingZeros drops a digit run's leading zeros, keeping the last digit so an all-zero run
// stays "0".
func trimLeadingZeros(r []rune) []rune {
	i := 0
	for i < len(r)-1 && r[i] == '0' {
		i++
	}
	return r[i:]
}

func isASCIIDigit(r rune) bool { return r >= '0' && r <= '9' }

// scan returns one root's rendered candidates, serving and refreshing the HEAD-keyed cache. Callers
// hold d.mu.
func (d *Discoverer) scan(root string) []string {
	head, err := d.git.HeadRev(root)
	if err != nil {
		// Missing dir / non-git / no HEAD: contributes nothing, NOT cached (re-checked cheaply next
		// call).
		return nil
	}

	if cached, ok := d.cache[root]; ok && cached.head == head {
		// Cache hit: reuse the candidate list WITHOUT re-running the expensive ls-files scan.
		return cached.cwds
	}

	// Cold or moved HEAD: re-scan and refresh the cache entry.
	files, err := d.git.ListTracked(root)
	if err != nil {
		// A transient ls-files failure skips this root and is NOT cached (retried next call).
		return nil
	}
	rendered := renderCandidates(root, files)
	d.cache[root] = entry{head: head, cwds: rendered}
	return rendered
}

// renderCandidates filters files (a root's `git ls-files` output, in order) to those whose basename
// is exactly CLAUDE.md and returns each containing folder rendered /work-relative, de-duplicated,
// preserving ls-files order. A root-level CLAUDE.md (path.Dir == ".") yields the root folder itself.
func renderCandidates(root string, files []string) []string {
	rendered := make([]string, 0)
	seen := map[string]bool{}
	for _, f := range files {
		if path.Base(f) != claudeMD {
			continue
		}
		dir := path.Dir(f) // "." for a root-level CLAUDE.md
		abs := root
		if dir != "." {
			// dir (from path.Dir on `ls-files` output) is always relative and root is already
			// absolute, so a plain filepath.Join is correct here — config.ResolveLaunchCwd (the rule
			// used for the repo-dir join above, where rel may be absolute) would behave identically
			// for this absolute-root + relative-subdir join but is the wrong altitude.
			abs = filepath.Join(root, dir)
		}
		display := workpath.Display(abs)
		if seen[display] {
			continue
		}
		seen[display] = true
		rendered = append(rendered, display)
	}
	return rendered
}
