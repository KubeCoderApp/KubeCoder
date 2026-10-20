package sandbox

import (
	"strings"
	"testing"
)

// The rule's nearest-root resolution: a path is writable when its deepest enclosing root is a
// writable one, so the knobs compose — a read-only cwd inside a writable root is read-only, a listed
// directory inside a read-only cwd is writable again — and /proc, /sys and /dev stay as they are.
func TestAllowsWriteNearestRoot(t *testing.T) {
	roCwd := Scope{
		Writable: []string{"/home/ubuntu", "/tmp", "/work/repo/out"},
		ReadOnly: []string{"/work/repo"},
	}
	roCwdInHome := Scope{
		Writable: []string{"/home/ubuntu", "/tmp"},
		ReadOnly: []string{"/home/ubuntu/proj"},
	}
	cases := []struct {
		name  string
		scope Scope
		path  string
		want  bool
	}{
		{"read-only cwd", roCwd, "/work/repo/main.go", false},
		{"read-only cwd itself", roCwd, "/work/repo", false},
		{"listed dir inside the read-only cwd", roCwd, "/work/repo/out/a.o", true},
		{"listed dir itself", roCwd, "/work/repo/out", true},
		{"a sibling sharing the root's prefix", roCwd, "/work/repo2/x", false},
		{"outside every root", roCwd, "/etc/passwd", false},
		{"the work root outside the cwd", roCwd, "/work/other/x", false},
		{"memory under home", roCwd, "/home/ubuntu/.claude/projects/p/memory/m.md", true},
		{"tmp", roCwd, "/tmp/scratch", true},
		{"/dev is untouched", roCwd, "/dev/null", true},
		{"/dev/shm is untouched", roCwd, "/dev/shm/x", true},
		{"/proc is untouched", roCwd, "/proc/self/fd", true},
		{"/sys is untouched", roCwd, "/sys/fs/cgroup/x", true},
		{"a /dev lookalike is not", roCwd, "/devices/x", false},
		{"read-only cwd inside home", roCwdInHome, "/home/ubuntu/proj/f", false},
		{"the rest of home stays writable", roCwdInHome, "/home/ubuntu/other/f", true},
		{"/ as a writable root", Scope{Writable: []string{"/"}}, "/etc/hosts", true},
		{"/ as a writable root under a read-only one", Scope{Writable: []string{"/"}, ReadOnly: []string{"/etc"}}, "/etc/hosts", false},
		{"an empty scope", Scope{}, "/tmp/x", false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := c.scope.AllowsWrite(c.path); got != c.want {
				t.Errorf("AllowsWrite(%q) = %v, want %v under %+v", c.path, got, c.want, c.scope)
			}
		})
	}
}

func TestValidate(t *testing.T) {
	cases := []struct {
		name    string
		scope   Scope
		wantErr string
	}{
		{"a well-formed scope", Scope{Writable: []string{"/home/ubuntu", "/tmp", "/dev/shm/w"}, ReadOnly: []string{"/work/repo"}}, ""},
		{"an empty scope", Scope{}, ""},
		{"a relative root", Scope{Writable: []string{"work"}}, `"work" is not an absolute, clean path`},
		{"a trailing slash", Scope{Writable: []string{"/work/"}}, `"/work/" is not an absolute, clean path`},
		{"a dot-dot root", Scope{ReadOnly: []string{"/work/../etc"}}, `"/work/../etc" is not an absolute, clean path`},
		{"both writable and read-only", Scope{Writable: []string{"/work/repo"}, ReadOnly: []string{"/work/repo"}}, "/work/repo is both writable and read-only"},
		{"read-only under /proc", Scope{ReadOnly: []string{"/proc/x"}}, "read-only root /proc/x lies under /proc"},
		{"read-only under /sys", Scope{ReadOnly: []string{"/sys/fs"}}, "read-only root /sys/fs lies under /sys"},
		{"read-only /dev itself", Scope{ReadOnly: []string{"/dev"}}, "read-only root /dev lies under /dev"},
		{"read-only under /dev/shm", Scope{ReadOnly: []string{"/dev/shm/x"}}, "read-only root /dev/shm/x lies under /dev"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			err := c.scope.Validate()
			if c.wantErr == "" {
				if err != nil {
					t.Fatalf("Validate() = %v, want nil", err)
				}
				return
			}
			if err == nil || !strings.Contains(err.Error(), c.wantErr) {
				t.Fatalf("Validate() = %v, want an error containing %q", err, c.wantErr)
			}
		})
	}
}
