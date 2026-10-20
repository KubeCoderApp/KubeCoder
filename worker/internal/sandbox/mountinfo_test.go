package sandbox

import (
	"slices"
	"strings"
	"testing"
)

// envMountinfo is an env pod's dev-container mount table, trimmed from this environment's
// /proc/self/mountinfo (2026-10-20): the overlay root, /proc, /dev and /sys with submounts, the
// /work PVC with a repo mounted under it, the home stack with its read-only and writable submounts,
// the projected files, the read-only worker image and the runtime sockets.
const envMountinfo = `4412 4413 0:577 / / rw,relatime - overlay overlay rw,lowerdir=/l,upperdir=/u,workdir=/w
4685 4412 0:594 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw
4686 4412 0:595 / /dev rw,nosuid - tmpfs tmpfs rw,size=65536k,mode=755,inode64
4687 4686 0:596 / /dev/pts rw,nosuid,noexec,relatime - devpts devpts rw,gid=5,mode=620,ptmxmode=666
4689 4412 0:415 / /sys ro,nosuid,nodev,noexec,relatime - sysfs sysfs ro
4690 4689 0:30 / /sys/fs/cgroup ro,nosuid,nodev,noexec,relatime - cgroup2 cgroup rw
4691 4412 0:38 /envs/x/work /work rw,relatime - zfs zpool5/kubecoder rw,xattr
4692 4412 8:17 /pods/p/shared-tmp /tmp rw,relatime - ext4 /dev/sdb1 rw
4693 4412 8:17 /pods/p/env-config /etc/kubecoder ro,relatime - ext4 /dev/sdb1 rw
4694 4412 8:17 /pods/p/run-kubecoder /run/kubecoder rw,relatime - ext4 /dev/sdb1 rw
4697 4412 0:38 /system/home /home/ubuntu rw,relatime - zfs zpool5/kubecoder rw,xattr
4698 4691 0:38 /repos/specs /work/KubeCoderSpecs rw,relatime - zfs zpool5/kubecoder rw,xattr
4700 4412 8:17 /pods/p/etc-hosts /etc/hosts rw,relatime - ext4 /dev/sdb1 rw
4701 4686 8:17 /pods/p/termination-log /dev/termination-log rw,relatime - ext4 /dev/sdb1 rw
4703 4686 0:377 / /dev/shm rw,relatime - tmpfs shm rw,size=65536k,inode64
4704 4412 0:411 / /opt/kubecoder/bin ro,relatime - overlay overlay rw
4707 4697 0:421 / /home/ubuntu/.local ro,relatime - overlay overlay rw
4708 4697 8:17 /pods/p/home-kube /home/ubuntu/.kube rw,relatime - ext4 /dev/sdb1 rw
4709 4697 0:38 /envs/x/home/.cache /home/ubuntu/.cache rw,relatime - zfs zpool5/kubecoder rw,xattr
4720 4412 8:17 /pods/p/run-user /run/user/1000 rw,relatime - ext4 /dev/sdb1 rw
4722 4708 0:383 /..data/config /home/ubuntu/.kube/config ro,relatime - tmpfs tmpfs rw
4383 4685 0:594 /bus /proc/bus ro,nosuid,nodev,noexec,relatime - proc proc rw
4389 4685 0:595 /null /proc/kcore rw,nosuid - tmpfs tmpfs rw,size=65536k,mode=755,inode64
`

func mustParse(t *testing.T, table string) []mount {
	t.Helper()
	mounts, err := parseMountinfo(strings.NewReader(table))
	if err != nil {
		t.Fatalf("parseMountinfo: %v", err)
	}
	return mounts
}

func TestParseMountinfo(t *testing.T) {
	mounts := mustParse(t, envMountinfo)
	if len(mounts) != 23 {
		t.Fatalf("parsed %d mounts, want 23", len(mounts))
	}
	want := map[string]mount{
		"/":                         {id: 4412, parent: 4413, point: "/"},
		"/sys":                      {id: 4689, parent: 4412, point: "/sys", readOnly: true},
		"/work/KubeCoderSpecs":      {id: 4698, parent: 4691, point: "/work/KubeCoderSpecs"},
		"/home/ubuntu/.local":       {id: 4707, parent: 4697, point: "/home/ubuntu/.local", readOnly: true},
		"/home/ubuntu/.kube/config": {id: 4722, parent: 4708, point: "/home/ubuntu/.kube/config", readOnly: true},
		"/proc/kcore":               {id: 4389, parent: 4685, point: "/proc/kcore"},
	}
	for point, w := range want {
		i := slices.IndexFunc(mounts, func(m mount) bool { return m.point == point })
		if i < 0 {
			t.Errorf("no mount at %s", point)
			continue
		}
		if mounts[i] != w {
			t.Errorf("mount at %s = %+v, want %+v", point, mounts[i], w)
		}
	}
}

// The kernel escapes a space, tab, newline and backslash in a mount point as \ooo; optional fields
// sit between the options and the separator.
func TestParseMountinfoEscapesAndOptionalFields(t *testing.T) {
	mounts := mustParse(t, `1 0 0:1 / / rw shared:1 - overlay overlay rw
2 1 0:2 / /mnt/with\040space ro,nosuid master:3 propagate_from:2 - tmpfs tmpfs rw
3 1 0:3 / /mnt/back\134slash\011tab rw,relatime - tmpfs tmpfs rw
4 1 0:4 / /mnt/trailing\0 rw - tmpfs tmpfs rw
`)
	got := []mount{mounts[1], mounts[2], mounts[3]}
	want := []mount{
		{id: 2, parent: 1, point: "/mnt/with space", readOnly: true},
		{id: 3, parent: 1, point: "/mnt/back\\slash\ttab"},
		{id: 4, parent: 1, point: `/mnt/trailing\0`},
	}
	if !slices.Equal(got, want) {
		t.Fatalf("parsed %+v, want %+v", got, want)
	}
}

func TestParseMountinfoRefusesMalformedLines(t *testing.T) {
	cases := []struct {
		name, table, wantErr string
	}{
		{"too few fields", "1 0 0:1 / /\n", "mountinfo line 1 has 5 fields"},
		{"a non-numeric ID", "1 0 0:1 / / rw - t t rw\nx 1 0:1 / /a rw - t t rw\n", `mountinfo line 2: mount ID "x"`},
		{"a non-numeric parent", "1 y 0:1 / / rw - t t rw\n", `mountinfo line 1: parent ID "y"`},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, err := parseMountinfo(strings.NewReader(c.table))
			if err == nil || !strings.Contains(err.Error(), c.wantErr) {
				t.Fatalf("parseMountinfo = %v, want an error containing %q", err, c.wantErr)
			}
		})
	}
}

// A mount a path lookup cannot land on — under a mount stacked on its root, under a sibling mounted
// on an ancestor of its mount point, or under a parent that is itself out of reach — is not one a
// change by path can reach.
func TestReachable(t *testing.T) {
	mounts := mustParse(t, `1 0 0:1 / / rw - overlay overlay rw
10 1 0:2 / /srv/x rw - tmpfs tmpfs rw
20 1 0:3 /srv /srv rw - overlay overlay rw
21 20 0:2 / /srv/x rw - tmpfs tmpfs rw
30 1 0:4 / /opt rw - tmpfs tmpfs rw
32 30 0:5 / /opt/y rw - tmpfs tmpfs rw
31 30 0:6 / /opt rw - tmpfs tmpfs rw
40 1 0:7 / /data/cache rw - tmpfs tmpfs rw
41 1 0:8 / /data rw - tmpfs tmpfs rw
`)
	var got []int
	for _, m := range reachable(mounts) {
		got = append(got, m.id)
	}
	// 10 is shadowed by its sibling 20's bind of /srv, 30 is covered by 31 and takes its child 32
	// with it, and 40 is shadowed by 41 mounted over its ancestor.
	want := []int{1, 20, 21, 31, 41}
	if !slices.Equal(got, want) {
		t.Fatalf("reachable = %v, want %v", got, want)
	}
}
