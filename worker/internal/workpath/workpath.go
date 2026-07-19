// Package workpath is the single DISPLAY-ONLY `/work`-relative render rule (D087), shared by the
// session picker (internal/sessioncli) and the launch-cwd discovery routine (internal/cwds) so the
// two render candidate directories identically. It owns ONLY the display transform — it never joins
// or resolves a cwd (that is config.ResolveLaunchCwd, the single launch-cwd rule).
package workpath

import "strings"

// workPrefix is the literal /work/ prefix (trailing slash) Display strips. The trailing slash is
// load-bearing: /work itself and /workshop are NOT children of /work and render verbatim.
const workPrefix = "/work/"

// Display renders an absolute cwd in the operator-facing relative-under-/work form (D087): a cwd
// beginning with the literal prefix "/work/" shows the segment after it (/work/DesignAssistant ->
// DesignAssistant, /work/a/b -> a/b); /work itself and any non-/work cwd (/home/me, /tmp/x,
// /workshop) render absolute verbatim. It never feeds launching, so the canonical recorded and
// launch forms always stay the absolute path. It is not purely cosmetic, though: the session picker
// compares the New tab's candidates against the rendered target in display space, so this render is
// that comparison's key and a change to it moves the match.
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
