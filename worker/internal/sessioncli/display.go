package sessioncli

import "strings"

// workPrefix is the literal /work/ prefix (trailing slash) displayCwd strips. The trailing slash
// is load-bearing: /work itself and /workshop are NOT children of /work and render verbatim.
const workPrefix = "/work/"

// displayCwd renders a recorded absolute cwd in the operator-facing relative-under-/work form
// (D087): a cwd beginning with the literal prefix "/work/" shows the segment after it
// (/work/DesignAssistant -> DesignAssistant, /work/a/b -> a/b); /work itself and any non-/work cwd
// (/home/me, /tmp/x, /workshop) render absolute verbatim. It is DISPLAY-ONLY (renderEntry + the
// no-TTY hint) — the stored cwd, the pwd filter match, and the launch cd target keep the canonical
// absolute form, so this never feeds back into matching or launching.
//
// A degenerate exact "/work/" (trailing slash) input would otherwise strip to "". In practice the
// recorded cwd is an absolute path without a trailing slash (os.Getwd and Claude's .cwd normalise
// it that way), so this is a defensive guard rather than an expected case: strip only when a
// non-empty segment follows the prefix, so the absolute path renders rather than an empty string.
func displayCwd(cwd string) string {
	if rest, ok := strings.CutPrefix(cwd, workPrefix); ok && rest != "" {
		return rest
	}
	return cwd
}
