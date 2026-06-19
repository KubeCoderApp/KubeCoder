package sessioncli

import (
	"fmt"
	"time"
)

// humanize renders a relative-time string for t against the reference instant now (injected so
// tests are deterministic — no date library). A zero/near-now or future time (clock skew) clamps
// to "just now". The buckets are seconds / minutes / hours / days, singular for 1.
func humanize(t, now time.Time) string {
	d := now.Sub(t)
	if d < time.Minute {
		// Covers zero/near-now and future times (negative d), clamped to "just now".
		return "just now"
	}
	switch {
	case d < time.Hour:
		return plural(int(d/time.Minute), "minute")
	case d < 24*time.Hour:
		return plural(int(d/time.Hour), "hour")
	default:
		return plural(int(d/(24*time.Hour)), "day")
	}
}

// plural renders "N unit ago" / "N units ago" (singular for n == 1).
func plural(n int, unit string) string {
	if n == 1 {
		return fmt.Sprintf("1 %s ago", unit)
	}
	return fmt.Sprintf("%d %ss ago", n, unit)
}
