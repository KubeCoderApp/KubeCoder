package renamecli

import "time"

// The propagation-wait window: after a successful rename the controller's best-effort push updates
// this pod's own /run/kubecoder/env-name; poll it to the controller's RETURNED target over this
// bounded window. The window is generous relative to the in-pod push latency; a timeout is the
// non-failing "renamed, propagation unobserved" outcome (the push is best-effort, CT-07).
const (
	renameWaitSeconds = 5.0
	renamePollSeconds = 0.1
)

// clock abstracts monotonic time + sleep so the propagation-wait is deterministic in tests (mirrors
// sessioncli's attach clock seam; unexported so it adds no second public clock).
type clock interface {
	monotonic() float64
	sleep(seconds float64)
}

type realClock struct{ start time.Time }

func newRealClock() *realClock { return &realClock{start: time.Now()} }

func (c *realClock) monotonic() float64    { return time.Since(c.start).Seconds() }
func (c *realClock) sleep(seconds float64) { time.Sleep(time.Duration(seconds * float64(time.Second))) }

// matches reports whether a single env-name read matches the controller's returned target:
//   - target == nil  ⇒ matches iff the file is ABSENT (a clear),
//   - target != nil  ⇒ matches iff the file is PRESENT and its (trimmed) content == *target.
//
// A read error is treated as "not present" — the same as absent — so a transient read failure does
// not falsely satisfy a present target and simply lets the poll retry.
func matches(name string, present bool, readErr error, target *string) bool {
	if readErr != nil {
		present = false
	}
	if target == nil {
		return !present
	}
	return present && name == *target
}

// waitForName polls the env-name file to the controller's returned target across the bounded window,
// returning true the instant it matches. Modelled on sessioncli.waitForSession: a fresh clock, a
// monotonic deadline, a CHECK-BEFORE-SLEEP loop (so a no-op / already-propagated push returns on the
// FIRST check with no full-window wait), sleep between polls (so tests never really sleep), and a
// trailing re-check. It returns false on timeout.
func waitForName(d Deps, target *string) bool {
	clk := d.NewClock()
	deadline := clk.monotonic() + renameWaitSeconds
	for clk.monotonic() < deadline {
		name, present, err := d.ReadEnvName(d.EnvNamePath)
		if matches(name, present, err, target) {
			return true
		}
		clk.sleep(renamePollSeconds)
	}
	name, present, err := d.ReadEnvName(d.EnvNamePath)
	return matches(name, present, err, target)
}
