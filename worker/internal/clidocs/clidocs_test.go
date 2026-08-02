package clidocs

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/spf13/cobra"
)

// testTree builds a small stand-in for the real `kc` tree: a root, a category with two members, a
// leaf verb with a flag, and a DisableFlagParsing command whose help is its Long (the `cexec`
// shape). The generator is exercised against this rather than the real tree so its own behaviour is
// pinned independently of what `kc` happens to expose today.
func testTree() *cobra.Command {
	root := &cobra.Command{Use: "kc", Short: "the CLI", Long: "kc is the CLI."}
	root.SetUsageTemplate((&cobra.Command{}).UsageTemplate() + "\nFull manual: https://example.test/help/\n")

	cat := &cobra.Command{Use: "session", Short: "session things"}
	cat.AddCommand(
		&cobra.Command{Use: "demo", Short: "demo one", RunE: func(*cobra.Command, []string) error { return nil }},
		&cobra.Command{Use: "attach <name>", Short: "attach to one", RunE: func(*cobra.Command, []string) error { return nil }},
	)

	leaf := &cobra.Command{Use: "cexec", Short: "exec", Long: "cexec long help", DisableFlagParsing: true,
		RunE: func(*cobra.Command, []string) error { return nil }}

	hidden := &cobra.Command{Use: "secret", Short: "hidden", Hidden: true,
		RunE: func(*cobra.Command, []string) error { return nil }}

	// Neither hidden NOR deprecated commands are part of the advertised surface (cobra keeps both out
	// of its help listings), so neither may get a page — and the coverage test in cmd/worker must not
	// demand one, which is why both sides share clidocs.Documented.
	deprecated := &cobra.Command{Use: "legacy", Short: "old", Deprecated: "use demo",
		RunE: func(*cobra.Command, []string) error { return nil }}

	root.AddCommand(cat, leaf, hidden, deprecated)
	return root
}

func pageByFile(t *testing.T, pages []Page, file string) Page {
	t.Helper()
	for _, p := range pages {
		if p.File == file {
			return p
		}
	}
	t.Fatalf("no page %q; have %v", file, fileNames(pages))
	return Page{}
}

func fileNames(pages []Page) []string {
	out := make([]string, 0, len(pages))
	for _, p := range pages {
		out = append(out, p.File)
	}
	return out
}

// The page set is exactly the index plus one page per VISIBLE command, at every depth — and the file
// name is a pure function of the command path (a new command must not rename its siblings' pages).
func TestRenderPageSet(t *testing.T) {
	pages, err := Render(testTree())
	if err != nil {
		t.Fatalf("Render: %v", err)
	}

	want := []string{"index.md", "kc.md", "kc-cexec.md", "kc-session.md", "kc-session-attach.md", "kc-session-demo.md"}
	got := map[string]bool{}
	for _, p := range pages {
		got[p.File] = true
	}
	for _, f := range want {
		if !got[f] {
			t.Errorf("page %q missing; have %v", f, fileNames(pages))
		}
	}
	if len(pages) != len(want) {
		t.Errorf("rendered %d pages (%v), want exactly %d — cobra's built-in help/completion get no page, "+
			"and a hidden or deprecated command gets none either", len(pages), fileNames(pages), len(want))
	}
	if got["kc-help.md"] || got["kc-completion.md"] || got["kc-secret.md"] || got["kc-legacy.md"] {
		t.Errorf("a built-in (help/completion), hidden, or deprecated command was given a page; have %v",
			fileNames(pages))
	}
}

// The documented set is ONE predicate, shared with the coverage test in cmd/worker: a command that
// gets no page must be one the gate does not demand a page for, or the drift gate reds permanently
// and tells its author to run the command that just failed.
func TestDocumented(t *testing.T) {
	cases := []struct {
		name string
		cmd  *cobra.Command
		want bool
	}{
		{"plain", &cobra.Command{Use: "demo"}, true},
		{"hidden", &cobra.Command{Use: "secret", Hidden: true}, false},
		{"deprecated", &cobra.Command{Use: "legacy", Deprecated: "use demo"}, false},
	}
	for _, c := range cases {
		if got := Documented(c.cmd); got != c.want {
			t.Errorf("Documented(%s) = %v, want %v", c.name, got, c.want)
		}
	}
}

// The body is the command's own help, VERBATIM inside a fenced block — including the usage-template
// footer — under a one-line heading. Nothing is reflowed or annotated.
func TestRenderCapturesHelpVerbatim(t *testing.T) {
	pages, err := Render(testTree())
	if err != nil {
		t.Fatalf("Render: %v", err)
	}

	page := pageByFile(t, pages, "kc-session-demo.md")
	if !strings.HasPrefix(page.Content, generatedNotice+"# kc session demo\n\n```text\n") {
		t.Errorf("page does not open with the notice + heading + fence; got:\n%s", page.Content)
	}
	if !strings.HasSuffix(page.Content, "\n```\n") {
		t.Errorf("page does not close its fence; got:\n%s", page.Content)
	}
	for _, want := range []string{
		"demo one",                                // the Short cobra renders above the usage
		"Usage:\n  kc session demo [flags]",       // the usage line, unreflowed
		"-h, --help   help for demo",              // the help flag cobra only adds while executing
		"Full manual: https://example.test/help/", // the root's footer, inherited by every child
	} {
		if !strings.Contains(page.Content, want) {
			t.Errorf("captured help missing %q; got:\n%s", want, page.Content)
		}
	}
}

// The root's capture is what the operator actually sees — so it lists cobra's built-in `help` and
// `completion` commands, which Execute() materialises and which therefore must be materialised here
// too (they still get no page of their own).
func TestRenderRootCaptureListsBuiltins(t *testing.T) {
	pages, err := Render(testTree())
	if err != nil {
		t.Fatalf("Render: %v", err)
	}
	root := pageByFile(t, pages, "kc.md")
	for _, want := range []string{"help", "completion", "session", "cexec"} {
		if !strings.Contains(root.Content, want) {
			t.Errorf("root capture does not list %q; got:\n%s", want, root.Content)
		}
	}
	for _, gone := range []string{"secret", "legacy"} {
		if strings.Contains(root.Content, gone) {
			t.Errorf("root capture lists the %q command — cobra keeps hidden AND deprecated commands out "+
				"of its listing, so the capture must not show them; got:\n%s", gone, root.Content)
		}
	}
}

// A DisableFlagParsing command (the `cexec` shape) is captured through the same render, so its Long
// — which IS its help — lands on the page rather than being skipped.
func TestRenderCapturesDisableFlagParsingCommand(t *testing.T) {
	pages, err := Render(testTree())
	if err != nil {
		t.Fatalf("Render: %v", err)
	}
	page := pageByFile(t, pages, "kc-cexec.md")
	if !strings.Contains(page.Content, "cexec long help") {
		t.Errorf("cexec page does not carry its Long (its help); got:\n%s", page.Content)
	}
}

// The index links every command page and carries each command's own one-line summary.
func TestRenderIndex(t *testing.T) {
	pages, err := Render(testTree())
	if err != nil {
		t.Fatalf("Render: %v", err)
	}
	index := pageByFile(t, pages, IndexFile)
	for _, want := range []string{
		"| [`kc`](kc.md) | the CLI |",
		"| [`kc session demo`](kc-session-demo.md) | demo one |",
		"| [`kc cexec`](kc-cexec.md) | exec |",
	} {
		if !strings.Contains(index.Content, want) {
			t.Errorf("index missing row %q; got:\n%s", want, index.Content)
		}
	}
	if strings.Contains(index.Content, "kc-secret.md") {
		t.Errorf("index links a hidden command; got:\n%s", index.Content)
	}
}

// The index still says `help` and `completion` get no page — that is true — but it must not tell the
// reader `kc`'s completion is the framework's stock behaviour: slice 091 registers dynamic candidates
// of its own, which is exactly what a reader would not go looking for after reading that claim.
func TestIndexDoesNotDisclaimCompletionAsStock(t *testing.T) {
	pages, err := Render(testTree())
	if err != nil {
		t.Fatalf("Render: %v", err)
	}
	index := pageByFile(t, pages, IndexFile)
	if !strings.Contains(index.Content, "no page here") {
		t.Errorf("the index no longer says `help` and `completion` have no page of their own; got:\n%s", index.Content)
	}
	if strings.Contains(index.Content, "behave as they do in any such tool") {
		t.Errorf("the index claims `kc`'s completion behaves like any other framework tool's; it registers its own candidates, so that is false:\n%s", index.Content)
	}
}

// Generate writes the tree, is idempotent (twice ⇒ byte-identical), and PRUNES a stale page a
// previous run left behind — a renamed command must show up as a deletion in the drift gate, not as
// a surviving orphan page.
func TestGenerateWritesPrunesAndIsIdempotent(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "cli")

	if err := Generate(testTree(), dir); err != nil {
		t.Fatalf("Generate: %v", err)
	}
	first := readDir(t, dir)

	stale := filepath.Join(dir, "kc-session-retired.md")
	if err := os.WriteFile(stale, []byte("orphan\n"), 0o644); err != nil {
		t.Fatalf("seed stale page: %v", err)
	}
	keep := filepath.Join(dir, "notes.txt")
	if err := os.WriteFile(keep, []byte("not a page\n"), 0o644); err != nil {
		t.Fatalf("seed non-page file: %v", err)
	}

	if err := Generate(testTree(), dir); err != nil {
		t.Fatalf("Generate (second run): %v", err)
	}
	second := readDir(t, dir)

	if _, ok := second["kc-session-retired.md"]; ok {
		t.Error("a stale generated page survived the regeneration — Generate must prune what it did not write")
	}
	if _, ok := second["notes.txt"]; !ok {
		t.Error("Generate removed a non-.md file — the prune is scoped to pages")
	}
	delete(second, "notes.txt")

	if len(first) != len(second) {
		t.Fatalf("second run wrote %d pages, first wrote %d", len(second), len(first))
	}
	for name, content := range first {
		if second[name] != content {
			t.Errorf("page %q is not byte-identical across runs — generation must be deterministic", name)
		}
	}
}

func readDir(t *testing.T, dir string) map[string]string {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatalf("read %s: %v", dir, err)
	}
	out := map[string]string{}
	for _, e := range entries {
		b, err := os.ReadFile(filepath.Join(dir, e.Name()))
		if err != nil {
			t.Fatalf("read %s: %v", e.Name(), err)
		}
		out[e.Name()] = string(b)
	}
	return out
}

// A help text containing a run of backticks must not shatter its page: the fence grows past the
// longest run instead of closing early.
func TestFenceGrowsPastBackticksInHelp(t *testing.T) {
	root := &cobra.Command{Use: "kc", Long: "quote a fence: ``` and ```` here."}
	pages, err := Render(root)
	if err != nil {
		t.Fatalf("Render: %v", err)
	}
	page := pageByFile(t, pages, "kc.md")
	if !strings.Contains(page.Content, "\n`````text\n") {
		t.Errorf("fence did not grow past the backtick run in the help text; got:\n%s", page.Content)
	}
	if !strings.HasSuffix(page.Content, "\n`````\n") {
		t.Errorf("closing fence does not match the opening one; got:\n%s", page.Content)
	}
}

func TestFileNameIsPureFunctionOfPath(t *testing.T) {
	cases := map[string]string{
		"kc":                         "kc.md",
		"kc cexec":                   "kc-cexec.md",
		"kc session create-headless": "kc-session-create-headless.md",
		"kc project lint":            "kc-project-lint.md",
	}
	for path, want := range cases {
		if got := FileName(path); got != want {
			t.Errorf("FileName(%q) = %q, want %q", path, got, want)
		}
	}
}
