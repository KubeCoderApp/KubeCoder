package main

import (
	"flag"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/spf13/cobra"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/clidocs"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/manual"
)

// unsetManualURL removes the manual-URL variable from this process for the duration of the test.
// The `kc` help footer is a function of the pod environment (slice 201), so the committed reference
// is generated and checked with it UNSET — the pages are then a property of this tree rather than of
// whichever machine ran the generator, and the CI drift gate holds wherever it runs. t.Setenv first
// registers the restore that os.Unsetenv alone would not.
func unsetManualURL(t *testing.T) {
	t.Helper()
	t.Setenv(manual.EnvVar, "")
	if err := os.Unsetenv(manual.EnvVar); err != nil {
		t.Fatalf("unset %s: %v", manual.EnvVar, err)
	}
}

// update regenerates the committed `kc` CLI reference instead of asserting on it — the golden
// convention the claudemd render test uses (worker/docs/testing.md). This is also the generator's
// invocation: it is what the Jenkinsfile's CLI-reference drift gate runs before staging + diffing
// the pages.
//
//	go test ./cmd/worker -run TestCLIReference -update      (from worker/)
var update = flag.Bool("update", false, "regenerate the committed kc CLI reference under manual/docs/reference/cli")

// cliReferenceDir is the committed reference, relative to this package (worker/cmd/worker) — the
// manual's `kc` section, which the manual image bakes and serves at /help/reference/cli/.
const cliReferenceDir = "../../../manual/docs/reference/cli"

// The committed pages ARE the current tree's help output: regenerate in memory and byte-compare with
// what is on disk, in both directions (a page that should not exist is drift too). This is the local
// mirror of the CI drift gate, so a `kc` change that forgets the manual fails here rather than at the
// end of the build — and, unlike the gate, it names the offending page.
func TestCLIReferenceIsCommitted(t *testing.T) {
	unsetManualURL(t)

	if *update {
		if err := clidocs.Generate(newRootCmd(), cliReferenceDir); err != nil {
			t.Fatalf("regenerate the CLI reference: %v", err)
		}
		t.Logf("regenerated %s — commit it, and give any NEW page its nav row in manual/mkdocs.yml", cliReferenceDir)
		return
	}

	pages, err := clidocs.Render(newRootCmd())
	if err != nil {
		t.Fatalf("render the CLI reference: %v", err)
	}

	committed := map[string]bool{}
	entries, err := os.ReadDir(cliReferenceDir)
	if err != nil {
		t.Fatalf("read the committed CLI reference: %v", err)
	}
	for _, e := range entries {
		if strings.HasSuffix(e.Name(), ".md") {
			committed[e.Name()] = true
		}
	}

	for _, p := range pages {
		delete(committed, p.File)
		got, err := os.ReadFile(filepath.Join(cliReferenceDir, p.File))
		if err != nil {
			t.Errorf("no committed page for %q: %v\n%s", p.CommandPath, err, regenHint)
			continue
		}
		if string(got) != p.Content {
			t.Errorf("committed page %s is stale (it is not this tree's help output).\n%s", p.File, regenHint)
		}
	}
	for orphan := range committed {
		t.Errorf("committed page %s documents no command in the tree.\n%s", orphan, regenHint)
	}
}

const regenHint = "Regenerate from worker/: go test ./cmd/worker -run TestCLIReference -update " +
	"(a NEW page also needs its nav row in manual/mkdocs.yml, or the manual's --strict build fails)."

// Every command in the real tree has a committed page — the check that stops a new `kc` subcommand
// from landing undocumented. It re-derives the expected file names from the tree rather than from the
// generator, so a bug in the generator's own naming cannot make this pass. What it does NOT re-derive
// is which commands are documented at all: that predicate is clidocs.Documented, shared with the
// generator on purpose — a second copy here could disagree and demand a page the generator refuses to
// write.
func TestCLIReferenceCoversEveryCommand(t *testing.T) {
	var walk func(c *cobra.Command)
	walk = func(c *cobra.Command) {
		if !clidocs.Documented(c) {
			return
		}
		file := strings.ReplaceAll(c.CommandPath(), " ", "-") + ".md"
		if _, err := os.Stat(filepath.Join(cliReferenceDir, file)); err != nil {
			t.Errorf("`%s` has no manual page (%s).\n%s", c.CommandPath(), file, regenHint)
		}
		for _, sub := range c.Commands() {
			walk(sub)
		}
	}
	walk(newRootCmd())
}
