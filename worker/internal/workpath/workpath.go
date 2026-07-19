// Package workpath is the single `/work`-relative render rule (D087), shared by the session picker
// (internal/sessioncli) and the launch-cwd discovery routine (internal/cwds) so the two render
// candidate directories identically. It owns ONLY the string transform — it never joins or resolves
// a cwd (that is config.ResolveLaunchCwd, the single launch-cwd rule).
package workpath

import "strings"

// workPrefix is the literal /work/ prefix (trailing slash) Display strips. The trailing slash is
// load-bearing: /work itself and /workshop are NOT children of /work and render verbatim.
const workPrefix = "/work/"

// Display renders an absolute cwd in the operator-facing relative-under-/work form (D087): a cwd
// beginning with the literal prefix "/work/" shows the segment after it (/work/DesignAssistant ->
// DesignAssistant, /work/a/b -> a/b); /work itself and any non-/work cwd (/home/me, /tmp/x,
// /workshop) render absolute verbatim.
//
// This render is NOT presentation-only. Its output IS the launch-cwd candidate list (internal/cwds
// renders each discovered folder through it), and the picker sends a candidate row's string VERBATIM
// as the launch cwd — so a rendered value is what reaches Client.Start, and config.ResolveLaunchCwd
// re-roots it onto /work to produce the absolute cwd finally recorded. The picker also compares the
// New tab's candidates against the rendered target in display space, so this is that comparison's
// key. Changing the render moves both the match and the directory a session launches in; whatever it
// emits must stay re-rootable.
//
// A degenerate exact "/work/" (trailing slash) input would otherwise strip to "". In practice the
// rendered cwd is an absolute path without a trailing slash, so this is a defensive guard: strip only
// when a non-empty segment follows the prefix, so the absolute path renders rather than "".
func Display(cwd string) string {
	if rest, ok := strings.CutPrefix(cwd, workPrefix); ok && rest != "" {
		return rest
	}
	return cwd
}
