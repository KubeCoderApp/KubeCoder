// Package fsutil holds filesystem helpers for the shared-identity dirs (tunnel auth).
//
// The shared store is a volume whose root may be owned by a different uid than the worker,
// so a copytree that preserves directory metadata raises a permission error. These helpers
// copy contents and file mode but never touch directory metadata, so a non-root worker can
// mirror into a foreign-owned shared dir.
package fsutil

import (
	"io/fs"
	"os"
	"path/filepath"
)

// MirrorDir recursively copies src's contents into dst (data + file mode, never dir stat).
func MirrorDir(src, dst string) error {
	if err := os.MkdirAll(dst, 0o755); err != nil {
		return err
	}
	return filepath.WalkDir(src, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		if rel == "." {
			return nil
		}
		target := filepath.Join(dst, rel)
		if d.IsDir() {
			return os.MkdirAll(target, 0o755)
		}
		if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
			return err
		}
		return CopyFile(path, target, nil)
	})
}

// CopyFile copies src to dst, creating dst's parent. When mode is nil the source file mode
// is preserved (matching shutil.copy); otherwise dst is chmod'd to *mode.
func CopyFile(src, dst string, mode *os.FileMode) error {
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	data, err := os.ReadFile(src)
	if err != nil {
		return err
	}
	perm := os.FileMode(0o644)
	if mode != nil {
		perm = *mode
	} else if info, err := os.Stat(src); err == nil {
		perm = info.Mode().Perm()
	}
	if err := os.WriteFile(dst, data, perm); err != nil {
		return err
	}
	// WriteFile honours the umask; re-apply the exact mode so the exec bit survives.
	return os.Chmod(dst, perm)
}
