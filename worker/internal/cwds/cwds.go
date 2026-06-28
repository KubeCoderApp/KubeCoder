// Package cwds discovers the env's launch-cwd candidates: the folders carrying a tracked
// `CLAUDE.md` across the env's configured repo dirs (D104). Each candidate is rendered
// `/work`-relative (D087, via internal/workpath) so the in-pod picker and the controller proxy
// render them identically. The scan is cached PER repo folder, keyed by that folder's
// `git rev-parse HEAD`, so an unchanged HEAD reuses the cached candidate list without re-running
// the more expensive `git ls-files`, and a Sync that moves HEAD lazily re-scans only that folder.
//
// The cache is daemon-private in-memory state served by both the surface-③ `GET /sessions/cwds`
// and the localhost `GET /local/sessions/cwds` endpoints, so the whole scan runs under a mutex.
package cwds

import (
	"path"
	"path/filepath"
	"strings"
	"sync"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/workpath"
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

// entry is one folder's cached scan: the HEAD it was scanned at and the already-rendered
// (/work-relative) candidate list for that folder.
type entry struct {
	head string
	cwds []string
}

// Discoverer scans the configured repo dirs for tracked-CLAUDE.md launch-cwd candidates and caches
// the result per folder, keyed by HEAD. It is concurrency-safe (both HTTP handlers can hit it).
type Discoverer struct {
	workRoot string
	repoDirs []string // snapshot of cfg.Env.RepoDirs at construction (configured order)
	git      gitSeam

	mu    sync.Mutex
	cache map[string]entry // key: absolute root path
}

// New builds a Discoverer from the resolved config, reading the work root + the ordered repo dirs
// and backing git on the supplied subprocess runner.
func New(cfg *config.Config, runner wexec.Runner) *Discoverer {
	return newWith(cfg.WorkRoot, cfg.Env.RepoDirs, runnerGit{runner: runner})
}

// newWith is the seam-injecting constructor the package tests use directly.
func newWith(workRoot string, repoDirs []string, git gitSeam) *Discoverer {
	return &Discoverer{
		workRoot: workRoot,
		repoDirs: repoDirs,
		git:      git,
		cache:    map[string]entry{},
	}
}

// Cwds is the public read the runtime.CwdLister seam exposes: it runs Discover and wraps the
// candidate list in the wire response.
func (d *Discoverer) Cwds() contracts.SessionCwdsResponse {
	return contracts.SessionCwdsResponse{Cwds: d.Discover()}
}

// Discover returns the env's launch-cwd candidates: each configured repo dir's tracked-CLAUDE.md
// folders, rendered /work-relative, in repo-dir order then `git ls-files` order. A missing /
// non-git / HEAD-less / tracked-CLAUDE.md-less root contributes nothing and never errors the whole
// scan; nil/empty repoDirs yields a non-nil empty slice with no git invoked. The whole scan runs
// under the mutex (coarse lock — the per-call git work is small and the cache hit path is cheap).
func (d *Discoverer) Discover() []string {
	out := make([]string, 0)
	if len(d.repoDirs) == 0 {
		return out
	}

	d.mu.Lock()
	defer d.mu.Unlock()

	for _, rel := range d.repoDirs {
		// Each repo dir is joined onto the work root through the SAME single rule the rest of the
		// worker uses (config.ResolveLaunchCwd) — an absolute rel is used verbatim, a relative one
		// is joined onto the work root exactly once.
		root := config.ResolveLaunchCwd(d.workRoot, rel)

		head, err := d.git.HeadRev(root)
		if err != nil {
			// Missing dir / non-git / no HEAD: contributes nothing, NOT cached (re-checked cheaply
			// next call).
			continue
		}

		if cached, ok := d.cache[root]; ok && cached.head == head {
			// Cache hit: reuse the candidate list WITHOUT re-running the expensive ls-files scan.
			out = append(out, cached.cwds...)
			continue
		}

		// Cold or moved HEAD: re-scan and refresh the cache entry.
		files, err := d.git.ListTracked(root)
		if err != nil {
			// A transient ls-files failure skips this root and is NOT cached (retried next call).
			continue
		}
		rendered := renderCandidates(root, files)
		d.cache[root] = entry{head: head, cwds: rendered}
		out = append(out, rendered...)
	}

	return out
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
