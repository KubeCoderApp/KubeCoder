package vscodeext

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// base anchors every fabricated mtime; at(n) is n minutes after it, so a larger n is more recent.
var base = time.Now().Add(-24 * time.Hour).Truncate(time.Second)

func at(minutes int) time.Time { return base.Add(time.Duration(minutes) * time.Minute) }

// commit is a well-formed 40-hex commit made of one repeated digit.
func commit(c string) string { return strings.Repeat(c, 40) }

func stable(c string) string { return "Stable-" + commit(c) }

// pruneHome is a fresh home tier and the Config the prune reads, with or without a code tunnel.
func pruneHome(t *testing.T, tunnel bool) *config.Config {
	t.Helper()
	cfg := &config.Config{Home: t.TempDir()}
	if tunnel {
		cfg.Env.CodeTunnel = &contracts.WorkerCodeTunnel{TunnelName: "ns-proj-abc123"}
	}
	return cfg
}

func remoteServers(cfg *config.Config) string {
	return filepath.Join(cfg.VscodeRemoteDir(), "cli", "servers")
}

func tunnelStore(cfg *config.Config) string {
	return filepath.Join(cfg.Home, config.VscodeServerDirname)
}

// plantTree fabricates a server tree named name under dir: its server entry point, the given run
// files (log.txt, pid.txt) at their mtimes, and the tree directory itself at dirTime.
func plantTree(t *testing.T, dir, name string, dirTime time.Time, files map[string]time.Time) {
	t.Helper()
	tree := filepath.Join(dir, name)
	writeFile(t, filepath.Join(tree, "server", "bin", "code-server"), "#!/bin/sh\n")
	for f, mtime := range files {
		writeFile(t, filepath.Join(tree, f), "x")
		setTime(t, filepath.Join(tree, f), mtime)
	}
	setTime(t, tree, dirTime)
}

// ran is the run-file set of a client server last started at mtime.
func ran(mtime time.Time) map[string]time.Time {
	return map[string]time.Time{"log.txt": mtime, "pid.txt": mtime}
}

func writeFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func setTime(t *testing.T, path string, mtime time.Time) {
	t.Helper()
	if err := os.Chtimes(path, mtime, mtime); err != nil {
		t.Fatal(err)
	}
}

func readFile(t *testing.T, path string) string {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

// assertEntries asserts dir holds exactly the named entries.
func assertEntries(t *testing.T, dir string, want ...string) {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, e := range entries {
		got = append(got, e.Name())
	}
	slices.Sort(want)
	if !slices.Equal(got, want) {
		t.Errorf("%s holds %q, want %q", dir, got, want)
	}
}

func assertExists(t *testing.T, paths ...string) {
	t.Helper()
	for _, path := range paths {
		if _, err := os.Lstat(path); err != nil {
			t.Errorf("%s: %v, want it untouched", path, err)
		}
	}
}

func prune(t *testing.T, cfg *config.Config) {
	t.Helper()
	if err := PruneStores(cfg); err != nil {
		t.Fatalf("PruneStores: %v", err)
	}
}

// Run-recency is the newest of the tree directory, its log.txt and its pid.txt: the two most recently
// run trees stay and every other goes, whichever of the three makes a tree recent. An absent lru.json
// is not created.
func TestPruneKeepsTheTwoMostRecentlyRunTrees(t *testing.T) {
	for _, newest := range []string{"tree directory", "log.txt", "pid.txt"} {
		t.Run(newest, func(t *testing.T) {
			cfg := pruneHome(t, false)
			servers := remoteServers(cfg)
			dirTime, files := at(1), ran(at(5))
			if newest == "tree directory" {
				dirTime = at(50)
			} else {
				files[newest] = at(50)
			}
			plantTree(t, servers, stable("a"), dirTime, files)
			plantTree(t, servers, stable("b"), at(1), ran(at(20)))
			plantTree(t, servers, stable("c"), at(2), ran(at(10)))

			prune(t, cfg)

			assertEntries(t, servers, stable("a"), stable("b"))
		})
	}
}

// The tree lru.json names first is kept beside the two most recently run, though its mtimes are older
// than theirs: it is the VS Code agent host's server, which writes no log.txt or pid.txt, so its
// mtime is its download time. lru.json is rewritten to the kept trees in the CLI's own order.
func TestPruneKeepsTheAgentHostTreeAtTheLruFront(t *testing.T) {
	cfg := pruneHome(t, false)
	servers := remoteServers(cfg)
	plantTree(t, servers, stable("1"), at(1), ran(at(60)))
	plantTree(t, servers, stable("2"), at(2), ran(at(50)))
	plantTree(t, servers, stable("3"), at(10), nil)
	plantTree(t, servers, stable("4"), at(30), ran(at(31)))
	writeFile(t, filepath.Join(servers, "lru.json"), `["`+stable("3")+`","`+stable("4")+`","`+stable("1")+`"]`)

	prune(t, cfg)

	assertEntries(t, servers, stable("1"), stable("2"), stable("3"), "lru.json")
	want := `["` + stable("3") + `","` + stable("1") + `","` + stable("2") + `"]`
	if got := readFile(t, filepath.Join(servers, "lru.json")); got != want {
		t.Errorf("lru.json = %s, want %s", got, want)
	}
}

// A front entry that names no finished tree on disk adds nothing to the kept set.
func TestPruneLruFrontNamingNoFinishedTreeAddsNothing(t *testing.T) {
	cases := []struct {
		label   string
		front   string
		planted bool
	}{
		{"absent tree", stable("9"), false},
		{"staging tree", stable("3") + ".staging-3f2a9c1e-8b4d-4e6f-a0b1-c2d3e4f5a6b7", true},
	}
	for _, c := range cases {
		t.Run(c.label, func(t *testing.T) {
			cfg := pruneHome(t, false)
			servers := remoteServers(cfg)
			plantTree(t, servers, stable("1"), at(1), ran(at(60)))
			plantTree(t, servers, stable("2"), at(2), ran(at(50)))
			plantTree(t, servers, stable("3"), at(3), ran(at(40)))
			if c.planted {
				plantTree(t, servers, c.front, at(70), nil)
			}
			writeFile(t, filepath.Join(servers, "lru.json"), `["`+c.front+`","`+stable("3")+`"]`)

			prune(t, cfg)

			assertEntries(t, servers, stable("1"), stable("2"), "lru.json")
		})
	}
}

// A store holding no more finished trees than the rule keeps loses none, and its lru.json is left
// byte for byte.
func TestPruneLeavesAStoreWithinTheRuleAlone(t *testing.T) {
	cfg := pruneHome(t, false)
	servers := remoteServers(cfg)
	plantTree(t, servers, stable("1"), at(1), ran(at(60)))
	plantTree(t, servers, stable("2"), at(2), ran(at(50)))
	plantTree(t, servers, stable("3"), at(3), nil)
	lru := "[\n  \"" + stable("3") + "\",\n  \"" + stable("1") + "\",\n  \"" + stable("2") + "\"\n]\n"
	writeFile(t, filepath.Join(servers, "lru.json"), lru)

	prune(t, cfg)

	assertEntries(t, servers, stable("1"), stable("2"), stable("3"), "lru.json")
	if got := readFile(t, filepath.Join(servers, "lru.json")); got != lru {
		t.Errorf("lru.json = %q, want it untouched %q", got, lru)
	}
}

// Every staging tree goes, of either form and however recent, and none is ever a kept tree. The CLI's
// .locks directory beside the trees stays as it is, lock files of deleted trees included.
func TestPruneDeletesEveryStagingTree(t *testing.T) {
	cfg := pruneHome(t, false)
	servers := remoteServers(cfg)
	plantTree(t, servers, stable("1"), at(1), ran(at(10)))
	plantTree(t, servers, stable("2")+".staging", at(90), ran(at(90)))
	plantTree(t, servers, stable("3")+".staging-3f2a9c1e-8b4d-4e6f-a0b1-c2d3e4f5a6b7", at(91), nil)
	plantTree(t, servers, stable("3")+".staging-0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", at(92), nil)
	writeFile(t, filepath.Join(servers, ".locks", stable("2")), "")
	writeFile(t, filepath.Join(servers, ".locks", stable("3")), "")

	prune(t, cfg)

	assertEntries(t, servers, stable("1"), ".locks")
	assertEntries(t, filepath.Join(servers, ".locks"), stable("2"), stable("3"))
}

// A top-level code-<commit> CLI binary survives exactly when a kept tree, of any quality, shares its
// commit.
func TestPruneDeletesTheCliBinariesOfUnkeptCommits(t *testing.T) {
	cfg := pruneHome(t, false)
	remote, servers := cfg.VscodeRemoteDir(), remoteServers(cfg)
	plantTree(t, servers, stable("1"), at(1), ran(at(60)))
	plantTree(t, servers, "Insiders-"+commit("2"), at(2), ran(at(50)))
	plantTree(t, servers, stable("3"), at(3), ran(at(40)))
	for _, c := range []string{"1", "2", "3", "4"} {
		writeFile(t, filepath.Join(remote, "code-"+commit(c)), "cli")
	}

	prune(t, cfg)

	assertEntries(t, remote, "cli", "code-"+commit("1"), "code-"+commit("2"))
}

// lru.json names exactly the kept trees: its existing order filtered to them, then any kept tree it
// lacks, most recently run first. Names of trees no longer on disk drop out.
func TestPruneRewritesTheLruToTheKeptTrees(t *testing.T) {
	cfg := pruneHome(t, false)
	servers := remoteServers(cfg)
	plantTree(t, servers, stable("1"), at(1), ran(at(60)))
	plantTree(t, servers, stable("2"), at(2), ran(at(50)))
	plantTree(t, servers, stable("3"), at(3), ran(at(40)))
	writeFile(t, filepath.Join(servers, "lru.json"), `["`+stable("9")+`","`+stable("3")+`","`+stable("2")+`"]`)

	prune(t, cfg)

	want := `["` + stable("2") + `","` + stable("1") + `"]`
	if got := readFile(t, filepath.Join(servers, "lru.json")); got != want {
		t.Errorf("lru.json = %s, want %s", got, want)
	}
}

// An lru.json that is not a list of names is left as it is and reported; the keep rule still runs,
// without a front entry.
func TestPruneLeavesAMalformedLruAsItIs(t *testing.T) {
	cfg := pruneHome(t, false)
	servers := remoteServers(cfg)
	plantTree(t, servers, stable("1"), at(1), ran(at(60)))
	plantTree(t, servers, stable("2"), at(2), ran(at(50)))
	plantTree(t, servers, stable("3"), at(3), ran(at(40)))
	lru := `{"order":["` + stable("3") + `"]}`
	writeFile(t, filepath.Join(servers, "lru.json"), lru)

	err := PruneStores(cfg)

	if err == nil || !strings.Contains(err.Error(), "lru.json") {
		t.Errorf("PruneStores error = %v, want the malformed lru.json reported", err)
	}
	assertEntries(t, servers, stable("1"), stable("2"), "lru.json")
	if got := readFile(t, filepath.Join(servers, "lru.json")); got != lru {
		t.Errorf("lru.json = %s, want it untouched %s", got, lru)
	}
}

// With the code tunnel off the tunnel store is emptied, whatever it holds, and the directory itself
// — an overlay mount point — stays. A symlink in it goes without its target.
func TestPruneEmptiesTheTunnelStoreWithTheTunnelOff(t *testing.T) {
	cfg := pruneHome(t, false)
	store := tunnelStore(cfg)
	plantTree(t, store, stable("1"), at(1), ran(at(60)))
	plantTree(t, store, stable("2")+".staging", at(2), nil)
	writeFile(t, filepath.Join(store, "lru.json"), `["`+stable("1")+`"]`)
	writeFile(t, filepath.Join(store, ".locks", stable("1")), "")
	writeFile(t, filepath.Join(store, "unknown"), "x")
	outside := filepath.Join(cfg.Home, "outside")
	writeFile(t, filepath.Join(outside, "keep"), "x")
	if err := os.Symlink(outside, filepath.Join(store, "link")); err != nil {
		t.Fatal(err)
	}

	prune(t, cfg)

	assertEntries(t, store)
	assertExists(t, filepath.Join(outside, "keep"))
}

// With the code tunnel on the tunnel store is the CLI's servers dir, pruned at its root by the same
// keep, staging and lru.json rules as the Remote-SSH store; its .locks and unknown entries stay.
func TestPruneKeepsTheTunnelStoreByTheSameRulesWithTheTunnelOn(t *testing.T) {
	cfg := pruneHome(t, true)
	store := tunnelStore(cfg)
	plantTree(t, store, stable("1"), at(1), ran(at(60)))
	plantTree(t, store, stable("2"), at(2), ran(at(50)))
	plantTree(t, store, stable("3"), at(10), nil)
	plantTree(t, store, stable("4"), at(30), ran(at(31)))
	plantTree(t, store, stable("5")+".staging-3f2a9c1e-8b4d-4e6f-a0b1-c2d3e4f5a6b7", at(90), nil)
	plantTree(t, store, stable("6")+".staging", at(91), nil)
	writeFile(t, filepath.Join(store, "lru.json"), `["`+stable("3")+`","`+stable("4")+`"]`)
	writeFile(t, filepath.Join(store, ".locks", stable("5")), "")
	writeFile(t, filepath.Join(store, "unknown"), "x")

	prune(t, cfg)

	assertEntries(t, store, stable("1"), stable("2"), stable("3"), "lru.json", ".locks", "unknown")
	want := `["` + stable("3") + `","` + stable("1") + `","` + stable("2") + `"]`
	if got := readFile(t, filepath.Join(store, "lru.json")); got != want {
		t.Errorf("lru.json = %s, want %s", got, want)
	}
}

// Apart from the tunnel-off wipe, the prune touches server trees, their staging siblings, lru.json
// and code-<commit> binaries only: data/, extensions/, the legacy bin/<commit> layout, the CLI's
// logs, and every entry it does not recognise survive, even an entry shaped like a tree or a
// binary that is not a directory or a regular file.
func TestPruneTouchesNothingElse(t *testing.T) {
	cfg := pruneHome(t, false)
	remote, servers := cfg.VscodeRemoteDir(), remoteServers(cfg)
	plantTree(t, servers, stable("1"), at(1), ran(at(60)))
	plantTree(t, servers, stable("2"), at(2), ran(at(50)))
	untouched := []string{
		filepath.Join(remote, "data", "Machine", "settings.json"),
		filepath.Join(remote, "extensions", "publisher.ext-1.0.0", "package.json"),
		filepath.Join(remote, "bin", commit("7"), "bin", "code-server"),
		filepath.Join(remote, ".cli."+commit("7")+".log"),
		filepath.Join(remote, "code-"+commit("8"), "not-a-binary"),
		filepath.Join(remote, "code-short"),
		filepath.Join(servers, "Stable-abc123", "server", "bin", "code-server"),
		filepath.Join(servers, "notes", "readme"),
		filepath.Join(servers, stable("5")),
		filepath.Join(servers, stable("6")+".staging"),
	}
	for _, path := range untouched {
		writeFile(t, path, "x")
	}
	if err := os.Symlink(filepath.Join(servers, stable("1")), filepath.Join(remote, "code-"+commit("9"))); err != nil {
		t.Fatal(err)
	}

	prune(t, cfg)

	assertExists(t, untouched...)
	assertExists(t, filepath.Join(remote, "code-"+commit("9")), filepath.Join(servers, stable("1")), filepath.Join(servers, stable("2")))
}

// A home tier with neither store is no failure, and the prune creates nothing in it.
func TestPruneOverMissingStores(t *testing.T) {
	for _, tunnel := range []bool{false, true} {
		cfg := pruneHome(t, tunnel)

		prune(t, cfg)

		assertEntries(t, cfg.Home)
	}
}

// A store the prune cannot list, or an entry it cannot delete, is reported and the prune carries on
// with everything else.
func TestPruneCarriesOnPastAFailure(t *testing.T) {
	t.Run("unlistable Remote-SSH store", func(t *testing.T) {
		cfg := pruneHome(t, false)
		writeFile(t, cfg.VscodeRemoteDir(), "not a directory")
		writeFile(t, filepath.Join(tunnelStore(cfg), "lru.json"), "[]")

		if err := PruneStores(cfg); err == nil {
			t.Error("PruneStores returned nil over an unlistable store")
		}
		assertEntries(t, tunnelStore(cfg))
	})
	t.Run("undeletable tree", func(t *testing.T) {
		if os.Geteuid() == 0 {
			t.Skip("root deletes from a read-only directory")
		}
		cfg := pruneHome(t, false)
		remote, servers := cfg.VscodeRemoteDir(), remoteServers(cfg)
		plantTree(t, servers, stable("1"), at(1), ran(at(60)))
		plantTree(t, servers, stable("2"), at(2), ran(at(50)))
		plantTree(t, servers, stable("3"), at(3), ran(at(40)))
		plantTree(t, servers, stable("4"), at(4), ran(at(30)))
		writeFile(t, filepath.Join(remote, "code-"+commit("4")), "cli")
		locked := filepath.Join(servers, stable("3"), "server")
		if err := os.Chmod(locked, 0o555); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.Chmod(locked, 0o755) })

		if err := PruneStores(cfg); err == nil {
			t.Error("PruneStores returned nil over an undeletable tree")
		}
		assertEntries(t, servers, stable("1"), stable("2"), stable("3"))
		assertEntries(t, remote, "cli")
	})
}
