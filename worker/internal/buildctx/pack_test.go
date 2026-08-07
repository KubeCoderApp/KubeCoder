package buildctx

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// entry is one archived path as the executor will see it: what kind of thing it is, the mode it
// carries, where it points if it is a link, and what it holds if it is a file.
type entry struct {
	kind byte
	mode fs.FileMode
	link string
	body string
}

// unpack reads a packed context back. It goes through gzip.NewReader deliberately: that is the
// constructor kaniko itself applies to stdin, so every test here also proves the stream is gzipped —
// a plain tar fails `gzip: invalid header` right there.
func unpack(t *testing.T, stream []byte) map[string]entry {
	t.Helper()
	gz, err := gzip.NewReader(bytes.NewReader(stream))
	if err != nil {
		t.Fatalf("read the stream as gzip, the way kaniko does: %v", err)
	}
	entries := map[string]entry{}
	tr := tar.NewReader(gz)
	for {
		header, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			t.Fatalf("read the next tar entry: %v", err)
		}
		body, err := io.ReadAll(tr)
		if err != nil {
			t.Fatalf("read the body of %s: %v", header.Name, err)
		}
		entries[header.Name] = entry{
			kind: header.Typeflag,
			mode: header.FileInfo().Mode().Perm(),
			link: header.Linkname,
			body: string(body),
		}
	}
	return entries
}

// names is the archived path set, sorted, for whole-set assertions: what is absent matters as much
// as what is present.
func names(entries map[string]entry) []string {
	out := make([]string, 0, len(entries))
	for name := range entries {
		out = append(out, name)
	}
	slices.Sort(out)
	return out
}

// tree writes a context from a path→body map, creating parents as it goes. A body ending in "/" is a
// directory, and "->" names a symlink's target.
func tree(t *testing.T, files map[string]string) string {
	t.Helper()
	dir := t.TempDir()
	for rel, body := range files {
		path := filepath.Join(dir, rel)
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatalf("mkdir for %s: %v", rel, err)
		}
		switch {
		case body == "/":
			if err := os.MkdirAll(path, 0o755); err != nil {
				t.Fatalf("mkdir %s: %v", rel, err)
			}
		case strings.HasPrefix(body, "->"):
			if err := os.Symlink(strings.TrimPrefix(body, "->"), path); err != nil {
				t.Fatalf("symlink %s: %v", rel, err)
			}
		default:
			if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
				t.Fatalf("write %s: %v", rel, err)
			}
		}
	}
	return dir
}

// pack runs the packer over dir and hands back what a build would receive.
func pack(t *testing.T, dir, dockerfile string) (map[string]entry, Report) {
	t.Helper()
	var stream bytes.Buffer
	report, err := Pack(&stream, dir, dockerfile)
	if err != nil {
		t.Fatalf("Pack(%s): %v", dir, err)
	}
	return unpack(t, stream.Bytes()), report
}

func TestPackCarriesTheTreeTheBuildWouldSee(t *testing.T) {
	dir := tree(t, map[string]string{
		"Dockerfile":           "FROM scratch\nCOPY . /\n",
		"bin/run.sh":           "#!/bin/sh\necho hi\n",
		"empty":                "/",
		"link":                 "->bin/run.sh",
		"nested/deep/file.txt": "deep",
	})
	if err := os.Chmod(filepath.Join(dir, "bin/run.sh"), 0o755); err != nil {
		t.Fatalf("chmod the executable: %v", err)
	}

	entries, _ := pack(t, dir, "Dockerfile")

	want := []string{"Dockerfile", "bin/", "bin/run.sh", "empty/", "link", "nested/", "nested/deep/", "nested/deep/file.txt"}
	if got := names(entries); !slices.Equal(got, want) {
		t.Fatalf("archived %v, want %v", got, want)
	}
	if got := entries["nested/deep/file.txt"].body; got != "deep" {
		t.Errorf("nested/deep/file.txt holds %q, want %q", got, "deep")
	}
	// The executable bit is the one mode a lost round trip breaks silently: a build's entrypoint
	// script arrives unrunnable.
	if got := entries["bin/run.sh"].mode; got != 0o755 {
		t.Errorf("bin/run.sh mode %v, want 0755", got)
	}
	if got := entries["Dockerfile"].mode; got != 0o644 {
		t.Errorf("Dockerfile mode %v, want 0644", got)
	}
	if got := entries["empty/"].kind; got != tar.TypeDir {
		t.Errorf("empty/ is type %q, want a directory", got)
	}
	// A symlink is archived as a link rather than followed, so what the tree points at is what the
	// image points at.
	if got := entries["link"]; got.kind != tar.TypeSymlink || got.link != "bin/run.sh" {
		t.Errorf("link archived as type %q → %q, want a symlink to bin/run.sh", got.kind, got.link)
	}
}

func TestPackCountsBytesOnBothSidesOfTheGzipWriter(t *testing.T) {
	dir := tree(t, map[string]string{
		"Dockerfile": "FROM scratch\n",
		"big.txt":    strings.Repeat("compress me ", 4096),
	})

	var stream bytes.Buffer
	report, err := Pack(&stream, dir, "Dockerfile")
	if err != nil {
		t.Fatalf("Pack: %v", err)
	}

	if report.Compressed != int64(stream.Len()) {
		t.Errorf("reported %d compressed bytes, %d crossed", report.Compressed, stream.Len())
	}
	gz, err := gzip.NewReader(bytes.NewReader(stream.Bytes()))
	if err != nil {
		t.Fatalf("read the stream as gzip: %v", err)
	}
	plain, err := io.Copy(io.Discard, gz)
	if err != nil {
		t.Fatalf("decompress the stream: %v", err)
	}
	if report.Uncompressed != plain {
		t.Errorf("reported %d uncompressed bytes, the stream holds %d", report.Uncompressed, plain)
	}
	// The headline is the uncompressed figure precisely because it is the bigger one — the quantity a
	// better .dockerignore shrinks, not what gzip happened to achieve on it.
	if report.Compressed >= report.Uncompressed {
		t.Errorf("compressed %d is not below uncompressed %d, so the counters sit on one side only", report.Compressed, report.Uncompressed)
	}
}

func TestPackDropsWhatTheIgnoreFileDrops(t *testing.T) {
	dir := tree(t, map[string]string{
		"Dockerfile":             "FROM scratch\n",
		".dockerignore":          "node_modules\n*.log\n**/*.tmp\n",
		"node_modules/pkg/index": "vendored",
		"app.log":                "noise",
		"src/main.go":            "package main",
		"src/scratch.tmp":        "scratch",
		"deep/deeper/notes.tmp":  "scratch",
		"deep/deeper/keep.md":    "kept",
	})

	entries, _ := pack(t, dir, "Dockerfile")

	// node_modules/ is absent as a DIRECTORY too: with no negation in play the walk skips it whole
	// rather than descending it to drop each entry.
	want := []string{".dockerignore", "Dockerfile", "deep/", "deep/deeper/", "deep/deeper/keep.md", "src/", "src/main.go"}
	if got := names(entries); !slices.Equal(got, want) {
		t.Fatalf("archived %v, want %v", got, want)
	}
}

func TestPackDescendsAnIgnoredDirectoryThatHasAnException(t *testing.T) {
	dir := tree(t, map[string]string{
		"Dockerfile":    "FROM scratch\n",
		".dockerignore": "logs\n!logs/keep.log\n",
		"logs/keep.log": "kept",
		"logs/drop.log": "dropped",
	})

	entries, _ := pack(t, dir, "Dockerfile")

	want := []string{".dockerignore", "Dockerfile", "logs/keep.log"}
	if got := names(entries); !slices.Equal(got, want) {
		t.Fatalf("archived %v, want %v", got, want)
	}
}

func TestPackAlwaysCarriesTheDockerfileAndItsIgnoreFile(t *testing.T) {
	// Client-side filtering is a transfer-size optimisation and nothing more, so the two files the
	// build cannot proceed without ride along however the patterns are written — here, one that
	// excludes the entire context.
	dir := tree(t, map[string]string{
		"Dockerfile":    "FROM scratch\n",
		".dockerignore": "*\n",
		"src/main.go":   "package main",
	})

	entries, _ := pack(t, dir, "Dockerfile")

	want := []string{".dockerignore", "Dockerfile"}
	if got := names(entries); !slices.Equal(got, want) {
		t.Fatalf("archived %v, want %v", got, want)
	}
}

func TestPackCarriesADockerfileUnderAnIgnoredDirectory(t *testing.T) {
	// The whole-directory skip is what makes this its own case: a name check inside the walk would
	// never see docker/Dockerfile, because the walk would never descend into docker/.
	dir := tree(t, map[string]string{
		"docker/Dockerfile": "FROM scratch\n",
		".dockerignore":     "docker\n",
		"src/main.go":       "package main",
	})

	entries, _ := pack(t, dir, "docker/Dockerfile")

	want := []string{".dockerignore", "docker/Dockerfile", "src/", "src/main.go"}
	if got := names(entries); !slices.Equal(got, want) {
		t.Fatalf("archived %v, want %v", got, want)
	}
}

func TestPackPrefersTheDockerfilesOwnIgnoreFile(t *testing.T) {
	// kaniko probes <dockerfile>.dockerignore first and takes it WHOLE — there is no merge — so the
	// root file's patterns must not reach this build at all.
	dir := tree(t, map[string]string{
		"Dockerfile":              "FROM scratch\n",
		"Dockerfile.dockerignore": "sibling-drops.txt\n*.dockerignore\n",
		".dockerignore":           "root-drops.txt\n",
		"sibling-drops.txt":       "dropped by the file in play",
		"root-drops.txt":          "dropped by the file that is not",
		"keep.txt":                "kept",
	})

	entries, _ := pack(t, dir, "Dockerfile")

	// The ignore file in play is force-included past its own `*.dockerignore` pattern; the root one
	// is not, because this build never consults it.
	want := []string{"Dockerfile", "Dockerfile.dockerignore", "keep.txt", "root-drops.txt"}
	if got := names(entries); !slices.Equal(got, want) {
		t.Fatalf("archived %v, want %v", got, want)
	}
}

func TestPackNamesThePathItCannotRead(t *testing.T) {
	// The walk runs as the dev-container user where the root builder used to read the tree itself, so
	// this boundary is new — and root does not have it: CI's golang image runs as root, where a 0000
	// file reads fine and there is no failure to name.
	if os.Geteuid() == 0 {
		t.Skip("running as root, which reads a mode-0000 file regardless")
	}
	dir := tree(t, map[string]string{
		"Dockerfile": "FROM scratch\n",
		"secret.txt": "root wrote this",
	})
	secret := filepath.Join(dir, "secret.txt")
	if err := os.Chmod(secret, 0o000); err != nil {
		t.Fatalf("chmod the unreadable file: %v", err)
	}

	_, err := Pack(io.Discard, dir, "Dockerfile")

	if err == nil {
		t.Fatal("packed a context holding a file this user cannot read")
	}
	if !strings.Contains(err.Error(), secret) {
		t.Errorf("error %q does not name %s", err, secret)
	}
}

func TestPackRefusesAContextThatIsNotADirectory(t *testing.T) {
	// The walk does not follow symlinks, its own root included, so a context that is one would
	// otherwise stream an empty tar and build an empty image.
	dir := tree(t, map[string]string{"real/Dockerfile": "FROM scratch\n"})
	link := filepath.Join(dir, "link")
	if err := os.Symlink(filepath.Join(dir, "real"), link); err != nil {
		t.Fatalf("symlink the context: %v", err)
	}

	_, err := Pack(io.Discard, link, "Dockerfile")

	if err == nil || !strings.Contains(err.Error(), link) {
		t.Fatalf("packing a symlinked context gave %v, want an error naming %s", err, link)
	}
}
