// Package envuse is the worker's account of the environment's use, which /status carries as
// `activity`: whether the environment is in use right now, and the newest instant of use its sources
// hold.
//
// In use means a VS Code window connected, an authenticated SSH or SFTP session open, or a Claude
// turn in flight in any session. The verdict is sampled on a tick and pokes the controller only when
// it flips, so a window's 5 s heartbeat never pokes; /status reads the sampled verdict and changes
// nothing.
package envuse

import (
	"context"
	"sync"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// Interval is how often the verdict is sampled. A window lapses ViewerGrace after its last report,
// so a departed window takes the environment out of use within the grace plus one tick.
const Interval = 5 * time.Second

// Window is the VS Code half: the viewer reports every connected window sends.
type Window interface {
	// LastReport returns when the last report arrived from any window (zero: none yet), and whether a
	// window is connected now.
	LastReport() (time.Time, bool)
}

// SSH is the sshd half.
type SSH interface {
	// OpenSessions counts the authenticated SSH and SFTP sessions open now.
	OpenSessions() int
}

// Turns is one session kind's half: the interactive manager, or the headless engine.
type Turns interface {
	// TurnInFlight reports whether any of its sessions has a turn in flight. A turn parked on the
	// operator is not in flight, and neither is a background shell its finished turn left running.
	TurnInFlight() bool
	// LastMessage returns the newest message instant its sessions hold, zero with none.
	LastMessage() time.Time
}

// Monitor samples the environment's use and reports it. It holds process memory only, so a fresh pod
// reports neither a past window nor a past SSH session.
type Monitor struct {
	window Window
	ssh    SSH
	// turns are consulted in order, and only while nothing cheaper already holds the environment in
	// use; the in-memory headless engine goes before the interactive manager's file reads.
	turns    []Turns
	now      func() time.Time
	interval time.Duration
	// signal is the shared status-changed poke (D126). It defaults to a no-op; main.go wires the shared
	// closure via SetStatusSignal.
	signal func()

	mu sync.Mutex
	// inUse is the verdict the last tick sampled — the one /status serves and every poke follows.
	inUse bool
	// sshSeen is the last instant an authenticated SSH session was known open: a tick that counted one,
	// or an authentication sshd logged. A session's end is therefore its last activity, to within a
	// tick.
	sshSeen time.Time
}

// New builds a monitor over the three halves of the environment's use.
func New(window Window, ssh SSH, turns ...Turns) *Monitor {
	return &Monitor{
		window:   window,
		ssh:      ssh,
		turns:    turns,
		now:      time.Now,
		interval: Interval,
		signal:   func() {},
	}
}

// SetStatusSignal wires the shared status-changed freshness closure (called once from main.go).
func (m *Monitor) SetStatusSignal(signal func()) {
	m.signal = signal
}

// Activity is /status's `activity`: the sampled verdict, and the newest instant of use the sources
// hold now — the last window report, the last instant an SSH session was known open, and the newest
// session message. It is nil where none holds one, and it is the newest real use whether or not the
// environment is in use now. Reading it changes nothing but a nudge exclusion it finds a session's
// own turn past, which it ends (session.Manager.LastMessage).
func (m *Monitor) Activity() contracts.EnvActivity {
	newest, _ := m.window.LastReport()
	for _, t := range m.turns {
		newest = later(newest, t.LastMessage())
	}
	m.mu.Lock()
	inUse := m.inUse
	newest = later(newest, m.sshSeen)
	m.mu.Unlock()

	activity := contracts.EnvActivity{InUse: inUse}
	if !newest.IsZero() {
		at := newest.UTC()
		activity.LastUsedAt = &at
	}
	return activity
}

// Login records an authentication sshd logged. A session can open and close between two ticks; the
// poke brings its instant to the controller when nothing else holds the environment in use, and is
// owed nothing when something does, because leaving use pokes.
func (m *Monitor) Login() {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.sshSeen = m.now()
	if !m.inUse {
		m.signal()
	}
}

// Run samples the verdict every interval until ctx is cancelled.
func (m *Monitor) Run(ctx context.Context) {
	ticker := time.NewTicker(m.interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			m.tick()
		}
	}
}

// tick samples the verdict once and pokes when it flips. The SSH count is taken on every tick, so the
// last instant a session was open stays current while a window also holds the environment in use.
func (m *Monitor) tick() {
	_, connected := m.window.LastReport()
	sshOpen := m.ssh.OpenSessions() > 0
	inUse := connected || sshOpen || m.turnInFlight()

	m.mu.Lock()
	defer m.mu.Unlock()
	if sshOpen {
		m.sshSeen = m.now()
	}
	if inUse != m.inUse {
		m.inUse = inUse
		m.signal()
	}
}

// turnInFlight reports whether any session kind has a turn in flight.
func (m *Monitor) turnInFlight() bool {
	for _, t := range m.turns {
		if t.TurnInFlight() {
			return true
		}
	}
	return false
}

// later returns the later of two instants.
func later(a, b time.Time) time.Time {
	if b.After(a) {
		return b
	}
	return a
}
