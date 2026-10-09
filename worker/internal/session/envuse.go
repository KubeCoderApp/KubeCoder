package session

import "time"

// The interactive half of the environment's use, which /status reports as `activity`: whether a turn
// is in flight in any interactive session, and the newest message their transcripts hold.

// useTarget is one registry row's keys for the environment's use.
type useTarget struct {
	name      string
	sessionId string
	cwd       string
}

// useTargets snapshots, under m.mu, the rows that have a conversation to read: a row with no recorded
// sessionId has no status file to match and no transcript to resolve.
func (m *Manager) useTargets() []useTarget {
	m.mu.Lock()
	defer m.mu.Unlock()
	state := m.read()
	targets := make([]useTarget, 0, len(state.Sessions))
	for _, s := range state.Sessions {
		if s.SessionId == "" {
			continue
		}
		targets = append(targets, useTarget{name: s.Name, sessionId: s.SessionId, cwd: s.Cwd})
	}
	return targets
}

// TurnInFlight reports whether any interactive session has a turn in flight: the newest status file
// for its conversation reads mid-turn and its tmux is alive. It is not the rows' `working` (D269): a
// background shell outliving its turn is working but holds no turn, and a turn parked on the operator
// holds none either. The status directory is read once, off m.mu, and tmux is asked only about the
// rows whose status claims a turn.
func (m *Manager) TurnInFlight() bool {
	targets := m.useTargets()
	if len(targets) == 0 {
		return false
	}
	status := listClaudeActivity(m.cfg.Home)
	for _, tg := range targets {
		if status.isMidTurn(tg.sessionId) && m.launcher.TmuxAlive(tg.name) {
			return true
		}
	}
	return false
}

// LastMessage returns the newest message instant across the interactive sessions' transcripts, zero
// when none resolves. It is D164's derivation with no fallback: the registry's stored lastActivityAt,
// which a restore seeds with the restart time and a resumed session's SessionStart report overwrites
// with the hook's wall-clock, never answers. The transcript reads run off m.mu.
func (m *Manager) LastMessage() time.Time {
	var newest time.Time
	for _, tg := range m.useTargets() {
		if at := m.activity.LastActivity(tg.sessionId, tg.cwd, time.Time{}); at.After(newest) {
			newest = at
		}
	}
	return newest
}
