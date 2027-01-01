package envname_test

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/envname"
)

// TS-01-01: Write creates the parent directory (which did not yet exist) and the file holds exactly
// "my-env\n".
func TestWriteCreatesDirAndFile(t *testing.T) {
	// A nested path whose parent dir does not yet exist, under a fresh temp dir.
	path := filepath.Join(t.TempDir(), "kubecoder", "env-name")

	if err := envname.Write(path, "my-env"); err != nil {
		t.Fatalf("Write: %v", err)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read back: %v", err)
	}
	if string(data) != "my-env\n" {
		t.Errorf("file content = %q, want %q (name + a single trailing newline)", string(data), "my-env\n")
	}
}

// TS-01-02: Read round-trips a written file, trimming the trailing newline and reporting present.
func TestReadRoundTripsTrimmed(t *testing.T) {
	path := filepath.Join(t.TempDir(), "env-name")
	if err := envname.Write(path, "my-env"); err != nil {
		t.Fatalf("Write: %v", err)
	}

	name, present, err := envname.Read(path)
	if err != nil {
		t.Fatalf("Read: %v", err)
	}
	if !present {
		t.Error("present = false, want true for a written file")
	}
	if name != "my-env" {
		t.Errorf("name = %q, want my-env (trailing newline trimmed)", name)
	}
}

// TS-01-03: Read of a non-existent path reports absent with no error.
func TestReadAbsentIsNotError(t *testing.T) {
	path := filepath.Join(t.TempDir(), "never-written")

	name, present, err := envname.Read(path)
	if err != nil {
		t.Fatalf("Read of an absent file returned an error: %v", err)
	}
	if present {
		t.Error("present = true, want false for an absent file")
	}
	if name != "" {
		t.Errorf("name = %q, want empty for an absent file", name)
	}
}

// TS-01-04: Remove deletes the file, and a second Remove is a no-op (idempotent, no error).
func TestRemoveIsIdempotent(t *testing.T) {
	path := filepath.Join(t.TempDir(), "env-name")
	if err := envname.Write(path, "my-env"); err != nil {
		t.Fatalf("Write: %v", err)
	}

	if err := envname.Remove(path); err != nil {
		t.Fatalf("first Remove: %v", err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Errorf("file still present after Remove (stat err = %v)", err)
	}
	if err := envname.Remove(path); err != nil {
		t.Errorf("second Remove must be a no-op, got: %v", err)
	}
}

// TS-01-05: Write whose parent cannot be created (a parent that is a regular file) returns a non-nil
// error so callers can log it non-fatally.
func TestWriteUnwritableParentErrors(t *testing.T) {
	dir := t.TempDir()
	// Make a regular file, then ask to write a child path UNDER it — MkdirAll on a path whose
	// ancestor is a regular file fails.
	blocker := filepath.Join(dir, "blocker")
	if err := os.WriteFile(blocker, []byte("x"), 0o644); err != nil {
		t.Fatalf("write blocker: %v", err)
	}
	path := filepath.Join(blocker, "env-name")

	if err := envname.Write(path, "my-env"); err == nil {
		t.Error("Write to a path under a regular file returned nil, want a non-nil error")
	}
}
