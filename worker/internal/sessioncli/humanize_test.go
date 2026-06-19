package sessioncli

import (
	"testing"
	"time"
)

// TS-04-15: the humanizer's relative-time buckets + edge cases against an injected fixed now.
func TestHumanizeBuckets(t *testing.T) {
	now := time.Date(2026, 6, 20, 12, 0, 0, 0, time.UTC)
	cases := []struct {
		name string
		t    time.Time
		want string
	}{
		{"exactly now", now, "just now"},
		{"a few seconds ago", now.Add(-30 * time.Second), "just now"},
		{"future clock skew", now.Add(5 * time.Minute), "just now"},
		{"one minute", now.Add(-1 * time.Minute), "1 minute ago"},
		{"minutes", now.Add(-45 * time.Minute), "45 minutes ago"},
		{"one hour", now.Add(-1 * time.Hour), "1 hour ago"},
		{"hours", now.Add(-5 * time.Hour), "5 hours ago"},
		{"one day", now.Add(-24 * time.Hour), "1 day ago"},
		{"days", now.Add(-72 * time.Hour), "3 days ago"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := humanize(c.t, now); got != c.want {
				t.Errorf("humanize(%v) = %q, want %q", c.t, got, c.want)
			}
		})
	}
}
