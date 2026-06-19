package fsutil

import (
	"os"
	"path/filepath"
	"testing"
)

func TestMirrorDirCopiesTreeAndMode(t *testing.T) {
	root := t.TempDir()
	src := filepath.Join(root, "src")
	if err := os.MkdirAll(filepath.Join(src, "sub"), 0o755); err != nil {
		t.Fatal(err)
	}
	mustWrite(t, filepath.Join(src, "token.json"), "auth", 0o644)
	mustWrite(t, filepath.Join(src, "sub", "nested"), "x", 0o644)
	mustWrite(t, filepath.Join(src, "run.sh"), "#!/bin/sh\n", 0o755)

	dst := filepath.Join(root, "dst")
	if err := MirrorDir(src, dst); err != nil {
		t.Fatalf("MirrorDir: %v", err)
	}

	if got := mustRead(t, filepath.Join(dst, "token.json")); got != "auth" {
		t.Errorf("token.json = %q, want auth", got)
	}
	if got := mustRead(t, filepath.Join(dst, "sub", "nested")); got != "x" {
		t.Errorf("nested = %q, want x", got)
	}
	info, err := os.Stat(filepath.Join(dst, "run.sh"))
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm()&0o111 == 0 {
		t.Errorf("run.sh mode = %v, want exec bit preserved", info.Mode().Perm())
	}
}

func mustWrite(t *testing.T, path, body string, mode os.FileMode) {
	t.Helper()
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
