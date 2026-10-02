// Package confighash records the hash of the env's `.kubecoder/config.yaml` as it stood when the pod
// started, and tells `kc env describe` whether the file has changed since. The worker daemon
// establishes the record at startup; describe compares it with the file as it stands now and, when
// they differ, warns that a `kc env restart` is needed to apply the edit.
//
// The record lives on the per-pod /run/kubecoder emptyDir and is written only when absent, so a
// worker restart inside the same pod keeps the hash the pod started with and a new pod starts fresh.
// A config.yaml missing at startup records nothing, and with no record there is never a warning.
package confighash

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
)

// DefaultPath is the per-pod record of the startup hash. It is the SINGLE literal source: config.Load
// defaults Config.ConfigHashPath to it and every site reads that field.
const DefaultPath = "/run/kubecoder/config-hash"

// Warning is the line `kc env describe` prints when the file differs from its startup hash.
const Warning = "The config.yaml file has changed since startup. Run kc env restart to apply any changes."

// ConfigPath is the primary checkout's config.yaml under the launch cwd (/work/<primary>).
func ConfigPath(launchCwd string) string {
	return filepath.Join(launchCwd, ".kubecoder", "config.yaml")
}

// Establish records the hash of configPath at hashPath unless a record already exists. A missing
// config.yaml is no error and records nothing. The write is tmp-then-rename, so a reader never sees a
// partial hash.
func Establish(configPath, hashPath string) error {
	if _, err := os.Stat(hashPath); err == nil {
		return nil
	} else if !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	sum, err := sum(configPath)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(hashPath), 0o755); err != nil {
		return err
	}
	tmp := hashPath + ".tmp"
	if err := os.WriteFile(tmp, []byte(sum+"\n"), 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, hashPath)
}

// Changed reports whether configPath no longer matches the hash recorded at hashPath. With no record
// it is false; a config.yaml that was recorded but can no longer be read has changed.
func Changed(configPath, hashPath string) bool {
	data, err := os.ReadFile(hashPath)
	if err != nil {
		return false
	}
	recorded := strings.TrimSpace(string(data))
	if recorded == "" {
		return false
	}
	current, err := sum(configPath)
	if err != nil {
		return true
	}
	return current != recorded
}

// sum is the hex SHA-256 of the file at path.
func sum(path string) (string, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	h := sha256.Sum256(data)
	return hex.EncodeToString(h[:]), nil
}
