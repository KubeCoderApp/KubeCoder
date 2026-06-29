// Package envname is the shared helper for the per-pod runtime env-name file
// (/run/kubecoder/env-name): the worker's startup establish, the surface-③ POST /env-name route,
// and the in-pod `worker env rename` propagation-wait poll all go through it so the three sites
// agree byte-for-byte on the path, the format (the name plus a trailing newline), and the
// present/absent semantics.
//
// The file is cosmetic — it feeds the in-pod shell prompt (a reader falls back to the pod hostname
// when it is absent), so a write/remove failure is never fatal; callers log it and proceed (D-A1).
// The path is a VALUE argument (the injectable seam): production threads cfg.EnvNamePath (defaulted
// to DefaultPath); tests pass a t.TempDir() path.
package envname

import (
	"os"
	"path/filepath"
	"strings"
)

// DefaultPath is the per-pod runtime env-name file. It is the SINGLE literal source: config.Load
// defaults Config.EnvNamePath to it and every write/read site reads that field, never a fresh
// DefaultPath.
const DefaultPath = "/run/kubecoder/env-name"

// Write creates the parent directory and atomically writes the name plus a trailing newline to
// path (tmp-then-rename, so a reader never sees a partial file — mirrors session.WriteRegistry). It
// returns any mkdir/write/rename error so the caller can log it non-fatally.
func Write(path, name string) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	data := []byte(name + "\n")
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// Remove deletes the env-name file, idempotently: an already-absent file is a no-op (no error). Any
// other removal error is returned so the caller can log it.
func Remove(path string) error {
	err := os.Remove(path)
	if err != nil && os.IsNotExist(err) {
		return nil
	}
	return err
}

// Read returns the current name (the file content with its trailing newline trimmed) and whether
// the file is present. An absent file returns ("", false, nil); any other read error is returned so
// the caller can decide (the poll treats a non-nil error as "not yet present").
func Read(path string) (name string, present bool, err error) {
	data, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return "", false, nil
		}
		return "", false, err
	}
	return strings.TrimSuffix(string(data), "\n"), true, nil
}
