package vscodeext

import (
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
)

// keepRecent is how many of a store's most recent server trees a prune keeps, beside the tree its
// lru.json names first.
const keepRecent = 2

// treeName matches a finished server tree's directory name, `<quality>-<commit>`.
var treeName = regexp.MustCompile(`^[A-Za-z]+-([0-9a-f]{40})$`)

// releaseName matches a finished editor release's directory name, the bare `<commit>`.
var releaseName = regexp.MustCompile(`^[0-9a-f]{40}$`)

// store is one kind of server store: the directory name a finished tree carries, and how recent a
// tree is.
type store struct {
	tree    *regexp.Regexp
	recency func(dir string, dirTime time.Time) time.Time
}

var (
	// clientStore is a VS Code CLI servers dir: a Remote-SSH client's and the code tunnel's.
	clientStore = store{tree: treeName, recency: lastRun}
	// releaseStore is the editor's serve-web release folder. A release writes no run files, so its
	// recency is its directory's own mtime: when it was unpacked.
	releaseStore = store{tree: releaseName, recency: func(_ string, dirTime time.Time) time.Time { return dirTime }}
)

// cliBinary matches the top-level `code-<commit>` VS Code CLI binary a Remote-SSH client installs
// into ~/.vscode-server.
var cliBinary = regexp.MustCompile(`^code-([0-9a-f]{40})$`)

// PruneStores prunes the env's three VS Code server stores, all per-env persistent overlays nothing
// else writes while the daemon starts. In ~/.vscode-server/cli/servers, and in ~/.vscode-cli-servers
// while the code tunnel is on (the store is then the tunnel CLI's own servers dir), it keeps the
// keepRecent most recently run server trees plus the one lru.json names first, and deletes every
// other server tree and every staging tree. It rewrites lru.json to the kept trees and deletes each
// top-level ~/.vscode-server/code-<commit> binary no kept tree shares a commit with. With the tunnel
// off it empties ~/.vscode-cli-servers and leaves the directory, an overlay mount point. The editor's
// serve-web/ release folder in the CLI data dir is pruned by the same keep, staging and lru.json
// rules, its keepRecent most recently unpacked releases kept; nothing beside that folder in the CLI
// data dir is touched. Nothing else in any store is touched. Every failure is collected and the prune
// carries on past it.
//
// It must finish before sshd, the editor and the setup chain start: a client, the tunnel or the
// editor running a server out of a store mid-prune would lose the tree under it.
func PruneStores(cfg *config.Config) error {
	p := &pruner{}
	remote := cfg.VscodeRemoteDir()
	if kept, listed := p.servers(filepath.Join(remote, "cli", "servers"), clientStore); listed {
		p.cliBinaries(remote, kept)
	}
	tunnel := filepath.Join(cfg.Home, config.VscodeServerDirname)
	if cfg.TunnelEnabled() {
		p.servers(tunnel, clientStore)
	} else {
		p.empty(tunnel)
	}
	if releases := cfg.ServeWebDir(); releases != "" {
		p.servers(releases, releaseStore)
	}
	return errors.Join(p.errs...)
}

type pruner struct {
	errs []error
}

// tree is one finished server tree and its recency.
type tree struct {
	name   string
	recent time.Time
}

// servers prunes one store of kind s and returns the names of the trees it keeps, most recent first
// and the lru.json front last. listed is false when the dir could not be read, so what it keeps is
// unknown; a missing dir keeps nothing.
func (p *pruner) servers(dir string, s store) (kept []string, listed bool) {
	entries, err := p.list(dir)
	if err != nil {
		return nil, false
	}
	var trees []tree
	for _, e := range entries {
		if !e.IsDir() {
			continue
		}
		name := e.Name()
		if staged, staging := stagedTree(name); staging {
			if s.tree.MatchString(staged) {
				p.remove(filepath.Join(dir, name))
			}
			continue
		}
		if !s.tree.MatchString(name) {
			continue
		}
		info, err := e.Info()
		if err != nil {
			p.errs = append(p.errs, err)
			continue
		}
		trees = append(trees, tree{name: name, recent: s.recency(filepath.Join(dir, name), info.ModTime())})
	}
	slices.SortFunc(trees, func(a, b tree) int {
		return cmp.Or(b.recent.Compare(a.recent), cmp.Compare(a.name, b.name))
	})

	for _, t := range trees[:min(keepRecent, len(trees))] {
		kept = append(kept, t.name)
	}
	lru := filepath.Join(dir, "lru.json")
	order, parsed := p.readLru(lru)
	if len(order) > 0 && !slices.Contains(kept, order[0]) &&
		slices.ContainsFunc(trees, func(t tree) bool { return t.name == order[0] }) {
		kept = append(kept, order[0])
	}
	for _, t := range trees {
		if !slices.Contains(kept, t.name) {
			p.remove(filepath.Join(dir, t.name))
		}
	}
	if parsed {
		p.rewriteLru(lru, order, kept)
	}
	return kept, true
}

// lastRun is a tree's run-recency: the newest mtime among the tree directory and the log.txt and
// pid.txt a client's server writes into it on every start. lru.json cannot rank client servers: the
// CLI moves a reused server in it only on download.
func lastRun(dir string, dirTime time.Time) time.Time {
	newest := dirTime
	for _, f := range []string{"log.txt", "pid.txt"} {
		if info, err := os.Stat(filepath.Join(dir, f)); err == nil && info.ModTime().After(newest) {
			newest = info.ModTime()
		}
	}
	return newest
}

// readLru reads the CLI's lru.json, most-recent-first. parsed is false when the file is absent or
// is not a list of names, and the file is then never rewritten: it is an undocumented CLI internal.
func (p *pruner) readLru(path string) (order []string, parsed bool) {
	raw, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, false
	}
	if err != nil {
		p.errs = append(p.errs, err)
		return nil, false
	}
	if err := json.Unmarshal(raw, &order); err != nil {
		p.errs = append(p.errs, fmt.Errorf("%s is not a list of names, left as it is: %w", path, err))
		return nil, false
	}
	return order, true
}

// rewriteLru rewrites lru.json to exactly the kept trees in the CLI's own order: the existing list
// filtered to them, then any kept tree the list lacks, in kept's order. An unchanged list is not
// written.
func (p *pruner) rewriteLru(path string, order, kept []string) {
	next := make([]string, 0, len(kept))
	for _, name := range append(slices.Clone(order), kept...) {
		if slices.Contains(kept, name) && !slices.Contains(next, name) {
			next = append(next, name)
		}
	}
	if slices.Equal(next, order) {
		return
	}
	raw, err := json.Marshal(next)
	if err != nil {
		p.errs = append(p.errs, err)
		return
	}
	if err := os.WriteFile(path, raw, 0o644); err != nil {
		p.errs = append(p.errs, err)
		return
	}
	slog.Info("rewrote a VS Code server store's lru.json to its kept trees", "path", path, "kept", next)
}

// cliBinaries deletes each code-<commit> binary directly under root whose commit is no kept tree's.
func (p *pruner) cliBinaries(root string, kept []string) {
	entries, err := p.list(root)
	if err != nil {
		return
	}
	commits := map[string]bool{}
	for _, name := range kept {
		commits[treeName.FindStringSubmatch(name)[1]] = true
	}
	for _, e := range entries {
		if !e.Type().IsRegular() {
			continue
		}
		if m := cliBinary.FindStringSubmatch(e.Name()); m != nil && !commits[m[1]] {
			p.remove(filepath.Join(root, e.Name()))
		}
	}
}

// empty deletes everything inside dir and leaves dir itself.
func (p *pruner) empty(dir string) {
	entries, err := p.list(dir)
	if err != nil {
		return
	}
	for _, e := range entries {
		p.remove(filepath.Join(dir, e.Name()))
	}
}

// list reads dir; a missing dir reads as empty, any other failure is recorded and returned.
func (p *pruner) list(dir string) ([]os.DirEntry, error) {
	entries, err := os.ReadDir(dir)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		p.errs = append(p.errs, err)
		return nil, err
	}
	return entries, nil
}

func (p *pruner) remove(path string) {
	if err := os.RemoveAll(path); err != nil {
		p.errs = append(p.errs, err)
		return
	}
	slog.Info("removed from a VS Code server store", "path", path)
}
