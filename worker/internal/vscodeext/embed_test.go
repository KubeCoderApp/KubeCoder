package vscodeext

import (
	"os"
	"path/filepath"
	"testing"
	"testing/fstest"
)

// TS-04-01: inject non-empty embed bytes through the fs.FS seam → materialize writes them to the
// (t.TempDir-overridden) target and returns ok=true. This is the LOCKED real-path assertion: it
// proves the on-disk write without depending on a committed .vsix.
func TestMaterializeWritesRealVsix(t *testing.T) {
	want := []byte("PK\x03\x04 fake vsix payload")
	src := fstest.MapFS{
		"embed/extension.vsix": {Data: want},
		"embed/.gitkeep":       {Data: []byte{}},
	}
	target := filepath.Join(t.TempDir(), "extension.vsix")

	ok, err := materialize(src, target)
	if err != nil {
		t.Fatalf("materialize returned error: %v", err)
	}
	if !ok {
		t.Fatalf("ok = false, want true (a real vsix is embedded)")
	}
	got, err := os.ReadFile(target)
	if err != nil {
		t.Fatalf("reading materialised vsix: %v", err)
	}
	if string(got) != string(want) {
		t.Fatalf("materialised bytes = %q, want %q", got, want)
	}
}

// TS-04-02: only the sentinel is embedded → materialize writes nothing and returns ok=false (the
// skip-when-absent branch the codetunnel argv relies on).
func TestMaterializeSentinelOnly(t *testing.T) {
	src := fstest.MapFS{
		"embed/.gitkeep": {Data: []byte{}},
	}
	target := filepath.Join(t.TempDir(), "extension.vsix")

	ok, err := materialize(src, target)
	if err != nil {
		t.Fatalf("materialize returned error: %v", err)
	}
	if ok {
		t.Fatalf("ok = true, want false (only the sentinel is embedded)")
	}
	if _, err := os.Stat(target); !os.IsNotExist(err) {
		t.Fatalf("target was written despite a sentinel-only embed: stat err = %v", err)
	}
}

// TS-04-03: the path Materialize writes is byte-identical to the constant the codetunnel argv
// references — a single source of truth. (codetunnel_test.go asserts the same constant flows into
// the argv; this pins it is the documented /opt/kubecoder-worker path.)
func TestVsixPathConstant(t *testing.T) {
	if VsixPath != "/opt/kubecoder-worker/extension.vsix" {
		t.Fatalf("VsixPath = %q, want /opt/kubecoder-worker/extension.vsix", VsixPath)
	}
}
