package fsutil

import (
	"os"
	"path/filepath"
	"testing"
)

func TestCopyFilePreservesContentsAndMode(t *testing.T) {
	root := t.TempDir()
	src := filepath.Join(root, "src")
	mustWrite(t, filepath.Join(src, "token.json"), "auth", 0o600)
	mustWrite(t, filepath.Join(src, "run.sh"), "#!/bin/sh\n", 0o755)

	// Copy into a not-yet-existing nested destination (parent is created).
	dst := filepath.Join(root, "dst", "nested")
	if err := CopyFile(filepath.Join(src, "token.json"), filepath.Join(dst, "token.json"), nil); err != nil {
		t.Fatalf("CopyFile token.json: %v", err)
	}
	if got := mustRead(t, filepath.Join(dst, "token.json")); got != "auth" {
		t.Errorf("token.json = %q, want auth", got)
	}
	info, err := os.Stat(filepath.Join(dst, "token.json"))
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Errorf("token.json mode = %v, want 0600 preserved from source", info.Mode().Perm())
	}

	// The exec bit survives the WriteFile umask re-chmod.
	if err := CopyFile(filepath.Join(src, "run.sh"), filepath.Join(dst, "run.sh"), nil); err != nil {
		t.Fatalf("CopyFile run.sh: %v", err)
	}
	info, err = os.Stat(filepath.Join(dst, "run.sh"))
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm()&0o111 == 0 {
		t.Errorf("run.sh mode = %v, want exec bit preserved", info.Mode().Perm())
	}
}

func mustWrite(t *testing.T, path, body string, mode os.FileMode) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(body), mode); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, mode); err != nil {
		t.Fatal(err)
	}
}

func mustRead(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}
