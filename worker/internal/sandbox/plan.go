package sandbox

import (
	"cmp"
	"slices"
	"strings"
)

// binds returns the roots the box binds onto themselves, before any remount: every root outside the
// untouched trees that no reachable mount sits exactly at. Such a root lies inside a mount the box
// may make read-only, and its own mount is what lets it keep its own writability. Shallowest first,
// so a deeper root's bind lands on the shallower one's.
func binds(mounts []mount, s Scope) []string {
	points := make(map[string]bool)
	for _, m := range reachable(mounts) {
		points[m.point] = true
	}
	var out []string
	for _, root := range s.roots() {
		if _, ok := untouchedTree(root); ok || points[root] || slices.Contains(out, root) {
			continue
		}
		out = append(out, root)
	}
	slices.SortFunc(out, func(a, b string) int {
		return cmp.Or(cmp.Compare(strings.Count(a, "/"), strings.Count(b, "/")), cmp.Compare(a, b))
	})
	return out
}

// remounts returns the mount points the box makes read-only, in table order: every reachable mount
// outside the untouched trees that is writable now and whose nearest root is a read-only one, or
// that no root encloses. A mount under a writable root keeps the writability it has.
func remounts(mounts []mount, s Scope) []string {
	var out []string
	for _, m := range reachable(mounts) {
		if m.readOnly {
			continue
		}
		if _, ok := untouchedTree(m.point); ok {
			continue
		}
		if writable, ok := s.nearestRoot(m.point); ok && writable {
			continue
		}
		out = append(out, m.point)
	}
	return out
}
