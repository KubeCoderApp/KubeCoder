package projectcli

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"strings"
)

// setupManifests are the dependency manifests a component's setup installs from, looked for in its
// working directory. One that changed since the component's last passing setup leaves what setup
// installed behind the code, and a test run against it fails on a missing module or entry point
// although the code is fine.
var setupManifests = []string{"pyproject.toml", "poetry.lock", "uv.lock"}

// setupStampPath returns where a component's setup stamp lives: in the checkout's git directory, so
// it never appears in the working tree, beside the pod-start walk's setup lock. ok=false when
// repoRoot has no .git directory (no repo root at all, or a worktree whose .git is a file): such a
// checkout keeps no stamp, and its test runs never warn.
func setupStampPath(repoRoot, component string) (string, bool) {
	if repoRoot == "" {
		return "", false
	}
	gitDir := filepath.Join(repoRoot, ".git")
	if info, err := os.Stat(gitDir); err != nil || !info.IsDir() {
		return "", false
	}
	return filepath.Join(gitDir, "kubecoder-setup-"+url.PathEscape(component)+".sha256"), true
}

// manifestDigests hashes each setup manifest present in cwd, keyed by file name; an absent or
// unreadable one has no entry.
func manifestDigests(cwd string) map[string]string {
	out := map[string]string{}
	for _, name := range setupManifests {
		b, err := os.ReadFile(filepath.Join(cwd, name))
		if err != nil {
			continue
		}
		sum := sha256.Sum256(b)
		out[name] = hex.EncodeToString(sum[:])
	}
	return out
}

// recordSetup stamps a component whose setup passed: one `<sha256>  <file>` line per setup manifest
// present in cwd, sha256sum's format, replacing the previous stamp in one rename. With none present
// it removes the stamp instead. It is best-effort and silent: a stamp that cannot be written only
// means the next test run has nothing to compare against.
func recordSetup(repoRoot, component, cwd string) {
	path, ok := setupStampPath(repoRoot, component)
	if !ok {
		return
	}
	digests := manifestDigests(cwd)
	if len(digests) == 0 {
		os.Remove(path)
		return
	}
	var b strings.Builder
	for _, name := range setupManifests {
		if sum, ok := digests[name]; ok {
			fmt.Fprintf(&b, "%s  %s\n", sum, name)
		}
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), filepath.Base(path)+".*")
	if err != nil {
		return
	}
	// 0644 like the setup lock, so an env running as another uid on a shared checkout reads it.
	err = tmp.Chmod(0o644)
	if err == nil {
		_, err = tmp.WriteString(b.String())
	}
	if cerr := tmp.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = os.Rename(tmp.Name(), path)
	}
	if err != nil {
		os.Remove(tmp.Name())
	}
}

// staleManifests lists the setup manifests in cwd that changed since the component's last passing
// setup — edited, added or removed — in setupManifests order. It is empty when the component has no
// stamp to compare against.
func staleManifests(repoRoot, component, cwd string) []string {
	path, ok := setupStampPath(repoRoot, component)
	if !ok {
		return nil
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	recorded := map[string]string{}
	for _, line := range strings.Split(string(data), "\n") {
		if sum, name, ok := strings.Cut(line, "  "); ok {
			recorded[name] = sum
		}
	}
	current := manifestDigests(cwd)
	var changed []string
	for _, name := range setupManifests {
		if recorded[name] != current[name] {
			changed = append(changed, name)
		}
	}
	return changed
}

// warnStaleSetup prints, on d.Err, the one line naming the setup manifests of a component that
// changed since its last passing setup. It only warns: the test statements run regardless, and the
// exit code is theirs.
func warnStaleSetup(d Deps, component, cwd string) {
	changed := staleManifests(d.Pwd, component, cwd)
	if len(changed) == 0 {
		return
	}
	fmt.Fprintf(d.Err, "kc project: %s: %s changed since the last `kc project setup`; run `kc project setup %s` if a module or entry point is missing\n",
		component, strings.Join(changed, ", "), component)
}
