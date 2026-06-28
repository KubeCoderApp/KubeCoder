package workpath

import "testing"

// TS-06-01 (D087): Display strips ONLY the literal "/work/" prefix; /work itself and any non-/work
// cwd render verbatim, and the degenerate "/work/" guards to verbatim (never the empty string).
func TestWorkpath_RelativeRendering(t *testing.T) {
	cases := []struct{ in, want string }{
		{"/work/Repo", "Repo"},
		{"/work/a/b", "a/b"},
		{"/work", "/work"},         // no trailing slash -> not a /work/ child
		{"/workshop", "/workshop"}, // literal /work/ test: /workshop is NOT a /work child
		{"/home/me", "/home/me"},   // outside /work -> verbatim
		{"/work/", "/work/"},       // degenerate: nothing after /work/ -> render absolute, never ""
		{"/work/DesignAssistant", "DesignAssistant"},
	}
	for _, c := range cases {
		if got := Display(c.in); got != c.want {
			t.Errorf("Display(%q) = %q, want %q", c.in, got, c.want)
		}
	}
}
