// Package buildctx packs a build context directory into the one stream the kaniko executor reads
// from `tar://stdin`: a gzipped tar whose entry names are relative to the context root.
//
// It runs in the DEV container, where /work is at its true path — the builder mounts no work dataset
// at all — so what the executor builds from is exactly what this package chose to send. Two of its
// rules are correctness rather than policy:
//
//   - **Gzip is mandatory.** kaniko constructs `gzip.NewReader(os.Stdin)` directly for a stdin
//     context, so a plain tar fails `gzip: invalid header` before a single entry is read.
//   - **The Dockerfile and the ignore file are always in the tar**, whatever the patterns say.
//     Everything the patterns drop is dropped only to move fewer bytes, which is what keeps a
//     disagreement between this matcher and kaniko's own a question of transfer size and never of
//     image contents.
//
// The size the caller reports is counted as the bytes go by, on both sides of the gzip writer. A
// streamed context has no size to announce up front, and an `st_size` pre-pass would be both a
// second walk and a lie — the sum of file sizes is not the number of bytes that cross.
package buildctx

import (
	"archive/tar"
	"compress/gzip"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"

	"github.com/moby/patternmatcher"
	"github.com/moby/patternmatcher/ignorefile"
)

// dockerignoreSuffix makes the per-dockerfile ignore file out of the dockerfile's own path, and
// rootIgnoreFile is the context-root one. Both spellings are kaniko's, not ours.
const (
	dockerignoreSuffix = ".dockerignore"
	rootIgnoreFile     = ".dockerignore"
)

// Report is what a completed pack cost, in the two units the transfer report is made of. Uncompressed
// is the headline: it is the quantity a better `.dockerignore` shrinks, so it is the units the only
// lever the operator has works in.
type Report struct {
	Uncompressed int64
	Compressed   int64
}

// Pack streams contextDir to w as the gzipped tar kaniko unpacks into /kaniko/buildcontext, and
// returns what crossed. dockerfile is the build's dockerfile path *relative to the context* — the
// caller has already normalised the flag — and it decides which ignore file applies as well as which
// entry can never be dropped.
//
// contextDir must be a directory rather than a symlink to one: the walk never follows links, its own
// root included.
func Pack(w io.Writer, contextDir, dockerfile string) (Report, error) {
	dockerfile = filepath.ToSlash(dockerfile)
	matcher, err := ignoreMatcher(contextDir, dockerfile)
	if err != nil {
		return Report{}, err
	}

	compressed := &counter{w: w}
	// BestSpeed: gzip here buys nothing but the format kaniko demands. The "wire" is a pipe between
	// two containers of one pod, so a cycle spent compressing harder is cost with no transfer saving
	// behind it.
	gz, err := gzip.NewWriterLevel(compressed, gzip.BestSpeed)
	if err != nil {
		return Report{}, err
	}
	uncompressed := &counter{w: gz}
	tw := tar.NewWriter(uncompressed)

	if err := walk(tw, contextDir, matcher); err != nil {
		return Report{}, err
	}
	if err := tw.Close(); err != nil {
		return Report{}, fmt.Errorf("finish the context tar: %w", err)
	}
	if err := gz.Close(); err != nil {
		return Report{}, fmt.Errorf("finish the context stream: %w", err)
	}
	return Report{Uncompressed: uncompressed.n, Compressed: compressed.n}, nil
}

// walk visits the context in lexical order and writes every entry the patterns leave standing.
func walk(tw *tar.Writer, contextDir string, matcher *patternmatcher.PatternMatcher) error {
	return filepath.WalkDir(contextDir, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			// The walk runs as the dev-container user, where the root builder used to read the tree
			// for itself, so a path this user cannot read has to name itself (R34).
			return fmt.Errorf("read %s: %w", path, err)
		}
		if path == contextDir {
			if !d.IsDir() {
				return fmt.Errorf("build context %s is not a directory", path)
			}
			return nil
		}
		rel, err := filepath.Rel(contextDir, path)
		if err != nil {
			return fmt.Errorf("relative path of %s: %w", path, err)
		}
		name := filepath.ToSlash(rel)
		skip, err := matcher.MatchesOrParentMatches(name)
		if err != nil {
			return fmt.Errorf("match %s against the ignore patterns: %w", name, err)
		}
		if skip {
			// An ignored directory is skipped whole only when no pattern can bring anything back out
			// of it; with a negation in play the walk descends and drops its entries one by one, the
			// directory's own entry included.
			if d.IsDir() && !matcher.Exclusions() {
				return fs.SkipDir
			}
			return nil
		}
		return writeEntry(tw, path, name, d)
	})
}

// writeEntry archives one path under the name the build will see it at. Modes, the executable bit,
// symlinks and empty directories all ride through, because what arrives has to build the image the
// tree would have built.
func writeEntry(tw *tar.Writer, path, name string, d fs.DirEntry) error {
	info, err := d.Info()
	if err != nil {
		return fmt.Errorf("read %s: %w", path, err)
	}
	link := ""
	if info.Mode()&fs.ModeSymlink != 0 {
		if link, err = os.Readlink(path); err != nil {
			return fmt.Errorf("read the symlink %s: %w", path, err)
		}
	}
	header, err := tar.FileInfoHeader(info, link)
	if err != nil {
		return fmt.Errorf("archive %s: %w", path, err)
	}
	header.Name = name
	if d.IsDir() {
		header.Name += "/"
	}
	if err := tw.WriteHeader(header); err != nil {
		return fmt.Errorf("archive %s: %w", path, err)
	}
	if !info.Mode().IsRegular() {
		return nil
	}
	f, err := os.Open(path)
	if err != nil {
		return fmt.Errorf("read %s: %w", path, err)
	}
	defer f.Close()
	if _, err := io.Copy(tw, f); err != nil {
		return fmt.Errorf("send %s: %w", path, err)
	}
	return nil
}

// ignoreMatcher builds the matcher the walk filters with: the context's own patterns, plus the
// negations that keep the Dockerfile and the ignore file in the tar however the patterns are written.
func ignoreMatcher(contextDir, dockerfile string) (*patternmatcher.PatternMatcher, error) {
	name, patterns, err := readIgnoreFile(contextDir, dockerfile)
	if err != nil {
		return nil, err
	}
	for _, always := range []string{name, dockerfile} {
		if patterns, err = forceInclude(patterns, always); err != nil {
			return nil, err
		}
	}
	matcher, err := patternmatcher.New(patterns)
	if err != nil {
		return nil, fmt.Errorf("parse the patterns in %s: %w", name, err)
	}
	return matcher, nil
}

// readIgnoreFile finds the ignore file this build will actually be filtered by and reads its
// patterns, returning its context-relative name (empty when the context carries none).
//
// The order is the build's, not a preference: kaniko probes `<dockerfile>.dockerignore` FIRST and
// takes it whole if it is there, with no merge into the context-root file
// (`pkg/util/fs_util.go:776-791`).
func readIgnoreFile(contextDir, dockerfile string) (string, []string, error) {
	for _, name := range []string{dockerfile + dockerignoreSuffix, rootIgnoreFile} {
		path := filepath.Join(contextDir, name)
		f, err := os.Open(path)
		if errors.Is(err, fs.ErrNotExist) {
			continue
		}
		if err != nil {
			return "", nil, fmt.Errorf("read %s: %w", path, err)
		}
		defer f.Close()
		patterns, err := ignorefile.ReadAll(f)
		if err != nil {
			return "", nil, fmt.Errorf("read %s: %w", path, err)
		}
		return name, patterns, nil
	}
	return "", nil, nil
}

// forceInclude appends the negation that brings name back into the tar when the context's own
// patterns would drop it — what the docker CLI does for exactly these two files.
//
// A negation rather than a name check in the walk is what also covers the file living UNDER an
// ignored directory, which the walk would otherwise skip whole and never reach.
func forceInclude(patterns []string, name string) ([]string, error) {
	if name == "" {
		return patterns, nil
	}
	matcher, err := patternmatcher.New(patterns)
	if err != nil {
		return nil, fmt.Errorf("parse the ignore patterns: %w", err)
	}
	excluded, err := matcher.MatchesOrParentMatches(name)
	if err != nil {
		return nil, fmt.Errorf("match %s against the ignore patterns: %w", name, err)
	}
	if !excluded {
		return patterns, nil
	}
	return append(patterns, "!"+name), nil
}

// counter is the meter the transfer report is made of: one on each side of the gzip writer, so the
// count is of bytes that actually went by rather than of a size guessed before the walk.
type counter struct {
	w io.Writer
	n int64
}

func (c *counter) Write(p []byte) (int, error) {
	n, err := c.w.Write(p)
	c.n += int64(n)
	return n, err
}
