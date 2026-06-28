package vscodeext

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
)

// setExecutable overrides the `executable` seam for the duration of the test (restored via
// t.Cleanup), so VsixPath resolves the sibling vsix off a fixed t.TempDir() layout rather than the
// real os.Executable() of the test binary.
func setExecutable(t *testing.T, fn func() (string, error)) {
	t.Helper()
	prev := executable
	t.Cleanup(func() { executable = prev })
	executable = fn
}

// TS-01-01: a present vsix at <tmp>/share/extension.vsix → VsixPath returns (path, true) where path
// is the cleaned ../share/extension.vsix sibling of the executable (<tmp>/bin/worker).
func TestVsixPathPresent(t *testing.T) {
	tmp := t.TempDir()
	exe := filepath.Join(tmp, "bin", "worker")
	share := filepath.Join(tmp, "share")
	if err := os.MkdirAll(share, 0o755); err != nil {
		t.Fatal(err)
	}
	vsix := filepath.Join(share, "extension.vsix")
	if err := os.WriteFile(vsix, []byte("PK\x03\x04 fake vsix payload"), 0o644); err != nil {
		t.Fatal(err)
	}
	setExecutable(t, func() (string, error) { return exe, nil })

	path, present := VsixPath()
	if !present {
		t.Fatalf("present = false, want true (a real vsix sits at %s)", vsix)
	}
	want := filepath.Join(tmp, "share", "extension.vsix")
	if path != want {
		t.Fatalf("path = %q, want %q (the cleaned ../share/extension.vsix sibling)", path, want)
	}
}

// TS-01-02: no file at the resolved path → VsixPath reports present=false (the dev-build absent path)
// while still computing the sibling path.
func TestVsixPathAbsent(t *testing.T) {
	tmp := t.TempDir()
	exe := filepath.Join(tmp, "bin", "worker")
	setExecutable(t, func() (string, error) { return exe, nil })

	path, present := VsixPath()
	if present {
		t.Fatalf("present = true, want false (no vsix at the resolved path)")
	}
	want := filepath.Join(tmp, "share", "extension.vsix")
	if path != want {
		t.Fatalf("path = %q, want %q (the sibling is still computed when absent)", path, want)
	}
}

// TS-01-03: an os.Executable() failure → VsixPath returns ("", false) — skip, never crash.
func TestVsixPathExecutableError(t *testing.T) {
	setExecutable(t, func() (string, error) { return "", errors.New("executable: not available") })

	path, present := VsixPath()
	if present {
		t.Fatalf("present = true, want false on an executable() error")
	}
	if path != "" {
		t.Fatalf("path = %q, want \"\" on an executable() error", path)
	}
}
