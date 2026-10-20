package sandbox

import (
	"bufio"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"
)

// mount is one line of /proc/self/mountinfo, as much of it as the box reads.
type mount struct {
	id     int
	parent int
	// point is the mount point, unescaped, relative to the process root.
	point string
	// readOnly is the per-mount read-only flag, not the superblock's.
	readOnly bool
}

// readMountinfo reads the calling process's mount table.
func readMountinfo() ([]mount, error) {
	f, err := os.Open("/proc/self/mountinfo")
	if err != nil {
		return nil, fmt.Errorf("read the mount table: %w", err)
	}
	defer func() { _ = f.Close() }()
	mounts, err := parseMountinfo(f)
	if err != nil {
		return nil, fmt.Errorf("read the mount table: %w", err)
	}
	return mounts, nil
}

// parseMountinfo parses the proc(5) mountinfo format: "ID PARENT MAJ:MIN ROOT POINT OPTIONS
// [OPTIONAL…] - FSTYPE SOURCE SUPEROPTIONS", one mount per line, fields split on single spaces with
// the space, tab, newline and backslash inside a field escaped as \ooo.
func parseMountinfo(r io.Reader) ([]mount, error) {
	var mounts []mount
	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 0, 64*1024), 1024*1024)
	for n := 1; sc.Scan(); n++ {
		fields := strings.Split(sc.Text(), " ")
		if len(fields) < 6 {
			return nil, fmt.Errorf("mountinfo line %d has %d fields, want at least 6", n, len(fields))
		}
		id, err := strconv.Atoi(fields[0])
		if err != nil {
			return nil, fmt.Errorf("mountinfo line %d: mount ID %q: %w", n, fields[0], err)
		}
		parent, err := strconv.Atoi(fields[1])
		if err != nil {
			return nil, fmt.Errorf("mountinfo line %d: parent ID %q: %w", n, fields[1], err)
		}
		opts := strings.Split(fields[5], ",")
		mounts = append(mounts, mount{
			id:       id,
			parent:   parent,
			point:    unescapeMountinfo(fields[4]),
			readOnly: opts[0] == "ro",
		})
	}
	if err := sc.Err(); err != nil {
		return nil, err
	}
	return mounts, nil
}

// unescapeMountinfo undoes the kernel's \ooo octal escaping of a mountinfo field.
func unescapeMountinfo(field string) string {
	if !strings.Contains(field, `\`) {
		return field
	}
	var b strings.Builder
	for i := 0; i < len(field); i++ {
		if field[i] == '\\' && i+3 < len(field) && isOctal(field[i+1]) && isOctal(field[i+2]) && isOctal(field[i+3]) {
			b.WriteByte((field[i+1]-'0')<<6 | (field[i+2]-'0')<<3 | (field[i+3] - '0'))
			i += 3
			continue
		}
		b.WriteByte(field[i])
	}
	return b.String()
}

func isOctal(c byte) bool { return c >= '0' && c <= '7' }

// reachable returns the mounts a path lookup lands on, in table order — the ones a change made by
// path reaches. A mount is out of reach when a sibling is mounted on an ancestor of its mount point —
// a mount stacked on its parent's root is such a sibling to all the others — or when its parent is
// out of reach; a mount with another stacked on its own root is passed through but never landed on.
func reachable(mounts []mount) []mount {
	byID := make(map[int]mount, len(mounts))
	for _, m := range mounts {
		byID[m.id] = m
	}
	shadowed := make(map[int]bool)
	covered := make(map[int]bool)
	for _, m := range mounts {
		for _, o := range mounts {
			if o.id == m.id {
				continue
			}
			if o.parent == m.parent && o.point != m.point && within(m.point, o.point) {
				shadowed[m.id] = true
			}
			if o.parent == m.id && o.point == m.point {
				covered[m.id] = true
			}
		}
	}
	var out []mount
	for _, m := range mounts {
		if covered[m.id] {
			continue
		}
		ok := true
		// The walk ends at the namespace's root, whose parent is outside the table; no chain is
		// longer than the table.
		for cur, steps := m, 0; steps < len(mounts); steps++ {
			if shadowed[cur.id] {
				ok = false
				break
			}
			parent, inTable := byID[cur.parent]
			if !inTable {
				break
			}
			cur = parent
		}
		if ok {
			out = append(out, m)
		}
	}
	return out
}
