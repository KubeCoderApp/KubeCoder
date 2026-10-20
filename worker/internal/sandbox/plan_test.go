package sandbox

import (
	"slices"
	"testing"
)

// envReadOnly is what the box makes read-only in envMountinfo when no root encloses /work: the
// overlay root, the /work PVC and the repo mounted under it, the projected /etc/hosts and the two
// writable runtime directories. /proc, /dev and /sys are never in it, nor what is read-only already.
var envReadOnly = []string{"/", "/work", "/run/kubecoder", "/work/KubeCoderSpecs", "/etc/hosts", "/run/user/1000"}

func TestPlanSandboxAlone(t *testing.T) {
	// `sandbox` alone in /work/KubeCoder: home, /tmp and the cwd are writable, the rest read-only.
	scope := Scope{Writable: []string{"/home/ubuntu", "/tmp", "/work/KubeCoder"}}
	before := mustParse(t, envMountinfo)

	// Home and /tmp are mounts of their own; the cwd lies inside /work, so it needs one.
	if got, want := binds(before, scope), []string{"/work/KubeCoder"}; !slices.Equal(got, want) {
		t.Errorf("binds = %v, want %v", got, want)
	}
	after := mustParse(t, envMountinfo+"5000 4691 0:38 /envs/x/work/KubeCoder /work/KubeCoder rw,relatime - zfs z rw\n")
	if got := remounts(after, scope); !slices.Equal(got, envReadOnly) {
		t.Errorf("remounts = %v, want %v", got, envReadOnly)
	}
}

func TestPlanReadOnlyCwdWithAListedDirInside(t *testing.T) {
	// The listed directory is deeper than the read-only cwd and listed first: the cwd is bound first,
	// so the listed directory's bind lands on it.
	scope := Scope{
		Writable: []string{"/home/ubuntu", "/tmp", "/work/KubeCoder/out"},
		ReadOnly: []string{"/work/KubeCoder"},
	}
	before := mustParse(t, envMountinfo)
	if got, want := binds(before, scope), []string{"/work/KubeCoder", "/work/KubeCoder/out"}; !slices.Equal(got, want) {
		t.Errorf("binds = %v, want %v", got, want)
	}
	after := mustParse(t, envMountinfo+
		"5000 4691 0:38 /envs/x/work/KubeCoder /work/KubeCoder rw,relatime - zfs z rw\n"+
		"5001 5000 0:38 /envs/x/work/KubeCoder/out /work/KubeCoder/out rw,relatime - zfs z rw\n")
	want := append(slices.Clone(envReadOnly), "/work/KubeCoder")
	if got := remounts(after, scope); !slices.Equal(got, want) {
		t.Errorf("remounts = %v, want %v", got, want)
	}
}

func TestPlanReadOnlyCwdInsideHome(t *testing.T) {
	// A read-only cwd inside home is read-only; the rest of home and every one of its submounts keep
	// the writability they have.
	scope := Scope{Writable: []string{"/home/ubuntu", "/tmp"}, ReadOnly: []string{"/home/ubuntu/proj"}}
	before := mustParse(t, envMountinfo)
	if got, want := binds(before, scope), []string{"/home/ubuntu/proj"}; !slices.Equal(got, want) {
		t.Errorf("binds = %v, want %v", got, want)
	}
	after := mustParse(t, envMountinfo+"5000 4697 0:38 /system/home/proj /home/ubuntu/proj rw,relatime - zfs z rw\n")
	want := append(slices.Clone(envReadOnly), "/home/ubuntu/proj")
	if got := remounts(after, scope); !slices.Equal(got, want) {
		t.Errorf("remounts = %v, want %v", got, want)
	}
}

func TestPlanReadOnlyCwdThatIsAMount(t *testing.T) {
	// A cwd that is a mount point of its own needs no bind: its own mount takes its own writability.
	scope := Scope{Writable: []string{"/home/ubuntu", "/tmp"}, ReadOnly: []string{"/work/KubeCoderSpecs"}}
	mounts := mustParse(t, envMountinfo)
	if got := binds(mounts, scope); len(got) != 0 {
		t.Errorf("binds = %v, want none", got)
	}
	if got := remounts(mounts, scope); !slices.Equal(got, envReadOnly) {
		t.Errorf("remounts = %v, want %v", got, envReadOnly)
	}
}

func TestPlanLeavesTheUntouchedTreesAlone(t *testing.T) {
	// A writable root inside /dev gets no bind, and nothing beneath /proc, /dev or /sys is remounted
	// even with no root enclosing them.
	scope := Scope{Writable: []string{"/dev/shm/work"}}
	mounts := mustParse(t, envMountinfo)
	if got := binds(mounts, scope); len(got) != 0 {
		t.Errorf("binds = %v, want none", got)
	}
	want := []string{"/", "/work", "/tmp", "/run/kubecoder", "/home/ubuntu", "/work/KubeCoderSpecs", "/etc/hosts",
		"/home/ubuntu/.kube", "/home/ubuntu/.cache", "/run/user/1000"}
	if got := remounts(mounts, scope); !slices.Equal(got, want) {
		t.Errorf("remounts = %v, want %v", got, want)
	}
}

func TestPlanSkipsWhatAPathCannotReach(t *testing.T) {
	// /data/cache was mounted before /data was mounted over its parent: a remount by its path would
	// land inside /data, so it is not one the box can or need touch.
	scope := Scope{}
	mounts := mustParse(t, `1 0 0:1 / / rw - overlay overlay rw
40 1 0:7 / /data/cache rw - tmpfs tmpfs rw
41 1 0:8 / /data rw - tmpfs tmpfs rw
`)
	if got, want := remounts(mounts, scope), []string{"/", "/data"}; !slices.Equal(got, want) {
		t.Errorf("remounts = %v, want %v", got, want)
	}
}

func TestBindsDeduplicatesARootListedTwice(t *testing.T) {
	scope := Scope{Writable: []string{"/work/KubeCoder", "/work/KubeCoder"}}
	if got, want := binds(mustParse(t, envMountinfo), scope), []string{"/work/KubeCoder"}; !slices.Equal(got, want) {
		t.Errorf("binds = %v, want %v", got, want)
	}
}
