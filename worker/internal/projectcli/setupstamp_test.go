package projectcli

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// stampManifest is a one-component repo whose setup and test each run one statement in the repo root.
const stampManifest = `
projects:
  root:
    setup: s1
    test: t1
`

// stampRepo makes a checkout with a .git directory and the given files at its root, and returns its
// root.
func stampRepo(t *testing.T, files map[string]string) string {
	t.Helper()
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, ".git"), 0o755); err != nil {
		t.Fatal(err)
	}
	for name, body := range files {
		writeFile(t, filepath.Join(root, name), body)
	}
	return root
}

func writeFile(t *testing.T, path, body string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
}

// runIn runs verb over the manifest in the checkout at root, failing the statements named in fail,
// and returns the exit code, the statements run, and what went to Err.
func runIn(t *testing.T, root, manifest, verb string, fail ...string) (int, []string, string) {
	t.Helper()
	r := &fakeRunner{fail: map[string]bool{}}
	for _, s := range fail {
		r.fail[s] = true
	}
	d, _, errb := depsFor(manifest, r)
	d.Pwd = root
	code := RunVerb(d, verb, nil, false)
	return code, r.ran(), errb.String()
}

// A test run after a passing setup, with the manifests untouched, prints nothing extra.
func TestTestAfterSetupWithUnchangedManifestsIsSilent(t *testing.T) {
	root := stampRepo(t, map[string]string{"pyproject.toml": "[project]\n", "uv.lock": "v1\n"})
	if code, _, _ := runIn(t, root, stampManifest, VerbSetup); code != 0 {
		t.Fatalf("setup exit = %d, want 0", code)
	}
	code, ran, errOut := runIn(t, root, stampManifest, VerbTest)
	if code != 0 || errOut != "" {
		t.Fatalf("test exit = %d, err %q; want 0 and nothing on Err", code, errOut)
	}
	if !equal(ran, []string{"t1"}) {
		t.Errorf("ran %v, want [t1]", ran)
	}
}

// A manifest edited, added or removed since the last passing setup is named in one warning line, and
// the test statements run regardless, the exit code theirs.
func TestTestWarnsOnManifestsChangedSinceSetup(t *testing.T) {
	root := stampRepo(t, map[string]string{"pyproject.toml": "[project]\n", "poetry.lock": "v1\n"})
	if code, _, _ := runIn(t, root, stampManifest, VerbSetup); code != 0 {
		t.Fatalf("setup exit = %d, want 0", code)
	}
	writeFile(t, filepath.Join(root, "pyproject.toml"), "[project]\ndependencies = [\"x\"]\n")
	os.Remove(filepath.Join(root, "poetry.lock"))
	writeFile(t, filepath.Join(root, "uv.lock"), "v1\n")

	code, ran, errOut := runIn(t, root, stampManifest, VerbTest, "t1")
	want := "kc project: root: pyproject.toml, poetry.lock, uv.lock changed since the last `kc project setup`; " +
		"run `kc project setup root` if a module or entry point is missing\n"
	if errOut != want {
		t.Errorf("Err = %q, want %q", errOut, want)
	}
	if code != exitError || !equal(ran, []string{"t1"}) {
		t.Errorf("exit = %d, ran %v; want the test statement's own failure (%d) after running [t1]", code, ran, exitError)
	}
}

// Only the changed manifest is named.
func TestTestWarningNamesOnlyTheChangedManifest(t *testing.T) {
	root := stampRepo(t, map[string]string{"pyproject.toml": "[project]\n", "uv.lock": "v1\n"})
	runIn(t, root, stampManifest, VerbSetup)
	writeFile(t, filepath.Join(root, "uv.lock"), "v2\n")

	_, _, errOut := runIn(t, root, stampManifest, VerbTest)
	if !strings.HasPrefix(errOut, "kc project: root: uv.lock changed since") {
		t.Errorf("Err = %q, want a warning naming uv.lock alone", errOut)
	}
}

// With no stamp there is nothing to compare against: a checkout never set up, one whose setup
// failed, and one without a .git directory all run their tests silently.
func TestTestWithoutStampIsSilent(t *testing.T) {
	t.Run("never set up", func(t *testing.T) {
		root := stampRepo(t, map[string]string{"uv.lock": "v1\n"})
		if _, _, errOut := runIn(t, root, stampManifest, VerbTest); errOut != "" {
			t.Errorf("Err = %q, want nothing", errOut)
		}
	})
	t.Run("setup failed", func(t *testing.T) {
		root := stampRepo(t, map[string]string{"uv.lock": "v1\n"})
		if code, _, _ := runIn(t, root, stampManifest, VerbSetup, "s1"); code != exitError {
			t.Fatalf("setup exit = %d, want %d", code, exitError)
		}
		writeFile(t, filepath.Join(root, "uv.lock"), "v2\n")
		if _, _, errOut := runIn(t, root, stampManifest, VerbTest); errOut != "" {
			t.Errorf("Err = %q, want nothing", errOut)
		}
	})
	t.Run("no .git directory", func(t *testing.T) {
		root := t.TempDir()
		writeFile(t, filepath.Join(root, "uv.lock"), "v1\n")
		runIn(t, root, stampManifest, VerbSetup)
		writeFile(t, filepath.Join(root, "uv.lock"), "v2\n")
		if _, _, errOut := runIn(t, root, stampManifest, VerbTest); errOut != "" {
			t.Errorf("Err = %q, want nothing", errOut)
		}
		if _, err := os.Stat(filepath.Join(root, ".git")); !os.IsNotExist(err) {
			t.Errorf("a checkout without .git must be left without one; stat err = %v", err)
		}
	})
}

// Each component is stamped from its own working directory and warned about on its own.
func TestStampIsPerComponent(t *testing.T) {
	const manifest = `
projects:
  alpha:
    setup: a-setup
    test: a-test
  beta:
    setup: b-setup
    test: b-test
`
	root := stampRepo(t, nil)
	for _, c := range []string{"alpha", "beta"} {
		if err := os.Mkdir(filepath.Join(root, c), 0o755); err != nil {
			t.Fatal(err)
		}
		writeFile(t, filepath.Join(root, c, "uv.lock"), "v1\n")
	}
	runIn(t, root, manifest, VerbSetup)
	writeFile(t, filepath.Join(root, "beta", "uv.lock"), "v2\n")

	_, _, errOut := runIn(t, root, manifest, VerbTest)
	if strings.Contains(errOut, "alpha") || !strings.Contains(errOut, "kc project: beta: uv.lock changed since") {
		t.Errorf("Err = %q, want one warning, for beta alone", errOut)
	}
}

// A passing setup with no manifest present removes the stamp an earlier one left, so a manifest added
// later is not compared against a stamp older than the last setup.
func TestSetupWithoutManifestsRemovesStamp(t *testing.T) {
	root := stampRepo(t, map[string]string{"uv.lock": "v1\n"})
	runIn(t, root, stampManifest, VerbSetup)
	stamp := filepath.Join(root, ".git", "kubecoder-setup-root.sha256")
	if _, err := os.Stat(stamp); err != nil {
		t.Fatalf("a passing setup must leave its stamp at %s: %v", stamp, err)
	}
	os.Remove(filepath.Join(root, "uv.lock"))
	runIn(t, root, stampManifest, VerbSetup)
	if _, err := os.Stat(stamp); !os.IsNotExist(err) {
		t.Errorf("stamp must be removed by a setup with no manifest present; stat err = %v", err)
	}
}

// The stamp lives in the git directory and leaves nothing else behind there.
func TestStampLeavesOnlyItsOwnFile(t *testing.T) {
	root := stampRepo(t, map[string]string{"uv.lock": "v1\n"})
	runIn(t, root, stampManifest, VerbSetup)
	entries, err := os.ReadDir(filepath.Join(root, ".git"))
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 || entries[0].Name() != "kubecoder-setup-root.sha256" {
		t.Errorf(".git holds %v, want the stamp alone", entries)
	}
}
