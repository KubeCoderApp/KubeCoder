// Package sandbox is the write-scope box a sandboxed session's processes run in: a fresh user and
// mount namespace in which every mount outside the scope's writable roots is read-only, entered as
// the caller's own uid with no capabilities. Start runs a command inside one; RunInit is the binary
// mode (InitName) that builds it between the namespace's creation and the command's exec.
package sandbox

import (
	"fmt"
	"path/filepath"
	"slices"
	"strings"
)

// ScopeEnvVar is the variable a boxed headless turn's environment carries its Scope in, as JSON. It
// is informational: the mounts are the enforcement.
const ScopeEnvVar = "KUBECODER_SANDBOX_SCOPE"

// Scope is a box's write scope: its writable roots and its read-only roots, each an absolute, clean
// path with no symlink in it.
type Scope struct {
	Writable []string `json:"writable"`
	ReadOnly []string `json:"readOnly"`
}

// untouchedTrees are left exactly as they are, every mount beneath them included: a read-only /proc
// breaks a nested user namespace's write of /proc/self/uid_map.
var untouchedTrees = []string{"/proc", "/sys", "/dev"}

// Validate refuses a scope the box cannot hold: a root that is not an absolute, clean path, a root
// that is both writable and read-only, and a read-only root inside a tree the box leaves as it is.
func (s Scope) Validate() error {
	for _, root := range slices.Concat(s.Writable, s.ReadOnly) {
		if !filepath.IsAbs(root) || filepath.Clean(root) != root {
			return fmt.Errorf("scope root %q is not an absolute, clean path", root)
		}
	}
	for _, root := range s.ReadOnly {
		if slices.Contains(s.Writable, root) {
			return fmt.Errorf("scope root %s is both writable and read-only", root)
		}
		if tree, ok := untouchedTree(root); ok {
			return fmt.Errorf("read-only root %s lies under %s, which the box leaves as it is", root, tree)
		}
	}
	return nil
}

// AllowsWrite reports whether the rule leaves path writable inside the box: path lies under one of
// the untouched trees, or its nearest enclosing root is a writable root. Whether path was writable
// outside the box is not its question. path is absolute and clean.
func (s Scope) AllowsWrite(path string) bool {
	if _, ok := untouchedTree(path); ok {
		return true
	}
	writable, ok := s.nearestRoot(path)
	return ok && writable
}

// nearestRoot finds the deepest root enclosing path (path itself included) and reports whether it is
// a writable one; ok is false when no root encloses path.
func (s Scope) nearestRoot(path string) (writable, ok bool) {
	best := -1
	for _, root := range s.Writable {
		if within(path, root) && len(root) > best {
			best, writable = len(root), true
		}
	}
	for _, root := range s.ReadOnly {
		if within(path, root) && len(root) >= best {
			best, writable = len(root), false
		}
	}
	return writable, best >= 0
}

// roots is every root of the scope, writable and read-only alike.
func (s Scope) roots() []string {
	return slices.Concat(s.Writable, s.ReadOnly)
}

// within reports whether path is root or lies beneath it, component-wise: /work/repo2 is not within
// /work/repo. Both are absolute and clean.
func within(path, root string) bool {
	return root == "/" || path == root || strings.HasPrefix(path, root+"/")
}

// untouchedTree names the untouched tree path lies in, if any.
func untouchedTree(path string) (string, bool) {
	for _, tree := range untouchedTrees {
		if within(path, tree) {
			return tree, true
		}
	}
	return "", false
}
