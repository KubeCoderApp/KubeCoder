// Package fsutil holds filesystem helpers for the shared-identity dir (tunnel auth).
//
// The shared store is a volume whose root may be owned by a different uid than the worker,
// so a copy that preserves directory metadata raises a permission error. CopyFile copies
// contents and file mode but never touches directory metadata, so a non-root worker can copy
// the auth token into a foreign-owned shared dir.
package fsutil

import (
	"os"
	"path/filepath"
)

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
