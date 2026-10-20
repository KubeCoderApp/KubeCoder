package sandbox

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// At every start the init refuses a root that is no longer the directory the scope was resolved to,
// naming it: gone, not a directory, or now reached through a symlink — never a bind that follows the
// link and narrows the scope silently.
func TestCheckRoot(t *testing.T) {
	dir := realTempDir(t)
	target := filepath.Join(dir, "target")
	if err := os.MkdirAll(filepath.Join(target, "sub"), 0o755); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(dir, "link")
	if err := os.Symlink(target, link); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(dir, "file")
	if err := os.WriteFile(file, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	gone := filepath.Join(dir, "gone")

	if err := checkRoot(target); err != nil {
		t.Errorf("checkRoot(%s) = %v, want nil for a directory", target, err)
	}
	cases := []struct {
		name, root, wantErr string
	}{
		{"a symlink", link, "scope root " + link + " resolves to " + target},
		{"under a symlink", filepath.Join(link, "sub"), "scope root " + filepath.Join(link, "sub") + " resolves to " + filepath.Join(target, "sub")},
		{"not a directory", file, "scope root " + file + " is not a directory"},
		{"gone", gone, "scope root " + gone + ": "},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			err := checkRoot(c.root)
			if err == nil || !strings.Contains(err.Error(), c.wantErr) {
				t.Fatalf("checkRoot(%s) = %v, want an error containing %q", c.root, err, c.wantErr)
			}
		})
	}
	if err := checkRoot(gone); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("checkRoot(%s) = %v, want it to wrap fs.ErrNotExist", gone, err)
	}
}
