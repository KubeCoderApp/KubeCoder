package setup

import "strings"

// shellQuote returns a POSIX-shell-safe single-token quoting of s, matching Python's
// shlex.quote: an empty string becomes ”, a string of only "safe" characters is returned
// unchanged, and anything else is wrapped in single quotes with embedded single quotes
// escaped as '"'"'.
func shellQuote(s string) string {
	if s == "" {
		return "''"
	}
	if isShellSafe(s) {
		return s
	}
	return "'" + strings.ReplaceAll(s, "'", `'"'"'`) + "'"
}

// isShellSafe matches shlex's _find_unsafe inverse: only these characters are safe unquoted.
func isShellSafe(s string) bool {
	for _, r := range s {
		switch {
		case r >= 'a' && r <= 'z':
		case r >= 'A' && r <= 'Z':
		case r >= '0' && r <= '9':
		case strings.ContainsRune("@%+=:,./-_", r):
		default:
			return false
		}
	}
	return true
}
