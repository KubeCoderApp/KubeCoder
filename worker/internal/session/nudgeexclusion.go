package session

import (
	"encoding/json"
	"log/slog"
	"strings"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// A restore nudge for a session whose turn had finished with a background shell still running — the
// interrupted wording sent on `shell` evidence — is kept out of the environment's use: its turn is
// never in flight and its messages are never the session's newest. The registry row's nudgeExclusion
// carries that from the restore that sends the nudge until the session's next turn of its own, so it
// holds across later pods; a later nudge resuming the excluded work carries it on, and a queued nudge
// drops it. A session's own lastActivityAt (D164) is not narrowed.
//
// The transcript cannot tell a shell nudge from a mid-turn one, as both carry the same wording, but it
// can tell any nudge from a turn of the session's own: a prompt after the exclusion's lastUsedAt that
// is not the interrupted wording.

// exclusionFacts is what the transcript says about a row's exclusion, read off the lock under the
// conversation keys it names: whether the session had a turn of its own since its exclusion was set,
// and its newest message, the prior use a new exclusion records.
type exclusionFacts struct {
	sessionId   string
	cwd         string
	ownTurn     bool
	lastMessage time.Time
}

// of returns the facts if they were read for entry's conversation, and none otherwise.
func (f exclusionFacts) of(entry contracts.SessionEntry) exclusionFacts {
	if f.sessionId == "" || f.sessionId != entry.SessionId || f.cwd != entry.Cwd {
		return exclusionFacts{}
	}
	return f
}

// readExclusionFacts reads the facts the named row's restore needs, from a snapshot taken under m.mu
// and transcript reads made off it: the own-turn scan when the row carries an exclusion, and the
// newest message when the restore is to start one. Caller must NOT hold the mutex.
func (m *Manager) readExclusionFacts(name string, evidence claudeVerdict) exclusionFacts {
	m.mu.Lock()
	state := m.read()
	idx := findIndex(state, name)
	var entry contracts.SessionEntry
	if idx >= 0 {
		entry = state.Sessions[idx]
	}
	m.mu.Unlock()

	if entry.SessionId == "" {
		return exclusionFacts{}
	}
	facts := exclusionFacts{sessionId: entry.SessionId, cwd: entry.Cwd}
	if entry.NudgeExclusion != nil {
		facts.ownTurn = ownTurnSince(m.cfg.Home, entry.SessionId, entry.Cwd, entry.NudgeExclusion.LastUsedAt)
	}
	if (entry.NudgeExclusion == nil || facts.ownTurn) && shellNudge(chooseNudge(entry, evidence.working), evidence) {
		facts.lastMessage = m.activity.LastActivity(entry.SessionId, entry.Cwd, time.Time{})
	}
	return facts
}

// shellNudge reports whether nudge is the interrupted one sent on background-shell evidence.
func shellNudge(nudge Nudge, evidence claudeVerdict) bool {
	return nudge == NudgeInterrupted && evidence.working && !evidence.midTurn
}

// exclusionAfter is the exclusion a row carries once the restore launches it with nudge. A queued
// nudge counts like the work it resumes and drops it; any other keeps one already in effect, and a
// shell nudge starts one, recording the session's newest message before it (nil when none resolves).
func exclusionAfter(current *contracts.NudgeExclusion, nudge Nudge, evidence claudeVerdict, facts exclusionFacts) *contracts.NudgeExclusion {
	if nudge == NudgeQueued {
		return nil
	}
	if current != nil || !shellNudge(nudge, evidence) {
		return current
	}
	exclusion := &contracts.NudgeExclusion{}
	if !facts.lastMessage.IsZero() {
		at := facts.lastMessage.UTC()
		exclusion.LastUsedAt = &at
	}
	return exclusion
}

// excluded reports whether tg's row is kept out of the environment's use now. An exclusion the
// transcript shows a turn of the session's own past is ended on the row as well, so it stays ended
// once that turn's prompt leaves the transcript's tail. The scan runs off m.mu.
func (m *Manager) excluded(tg useTarget) bool {
	if tg.exclusion == nil {
		return false
	}
	if !ownTurnSince(m.cfg.Home, tg.sessionId, tg.cwd, tg.exclusion.LastUsedAt) {
		return true
	}
	m.endExclusion(tg)
	return false
}

// endExclusion clears the row's exclusion when the re-read row still carries the one tg was taken
// with, on the same conversation. It writes nothing under the shutdown mark, which keeps the SIGTERM
// flip the pod's last registry mutation; the next read or restore ends it instead. Caller must NOT
// hold the mutex.
func (m *Manager) endExclusion(tg useTarget) {
	m.mu.Lock()
	defer m.mu.Unlock()

	if m.shuttingDown {
		return
	}
	state := m.read()
	idx := findIndex(state, tg.name)
	if idx < 0 {
		return
	}
	e := &state.Sessions[idx]
	if e.SessionId != tg.sessionId || e.Cwd != tg.cwd || !sameExclusion(e.NudgeExclusion, tg.exclusion) {
		return
	}
	e.NudgeExclusion = nil
	if m.write(state, "op", "nudge-exclusion-end", "name", tg.name) == nil {
		slog.Info("session had a turn of its own; its use counts again", "name", tg.name)
	}
}

// sameExclusion reports whether two exclusions are the same one: both present, with the same prior
// use.
func sameExclusion(a, b *contracts.NudgeExclusion) bool {
	if a == nil || b == nil {
		return false
	}
	if a.LastUsedAt == nil || b.LastUsedAt == nil {
		return a.LastUsedAt == nil && b.LastUsedAt == nil
	}
	return a.LastUsedAt.Equal(*b.LastUsedAt)
}

// turnRecord is the own-turn scan's projection of one transcript record: its timestamp, its
// attachment, and the fields the title chain reads a prompt from.
type turnRecord struct {
	Timestamp  string          `json:"timestamp"`
	Attachment json.RawMessage `json:"attachment"`
	titleRecord
}

// ownTurnSince reports whether the transcript's tail holds a turn of the session's own timestamped
// after since, or anywhere in the tail when since is nil.
func ownTurnSince(home, sessionId, cwd string, since *time.Time) bool {
	own := false
	scanTranscriptTail(home, sessionId, cwd, func(rec turnRecord) {
		if own || !ownPrompt(rec) {
			return
		}
		if since == nil {
			own = true
			return
		}
		ts, err := time.Parse(time.RFC3339, rec.Timestamp)
		own = err == nil && ts.After(*since)
	})
	return own
}

// ownPrompt reports whether rec opens a turn of the session's own: a prompt as Claude's resume list
// reads one (normalizePrompt), or a slash command, other than the interrupted nudge's wording. A prompt
// typed while a turn ran is read on the same terms from its queued_command attachment, as Claude writes
// no user record for it. A tool result, a meta record, a task notification and an interruption marker
// open none.
func ownPrompt(rec turnRecord) bool {
	var command string
	var prompt bool
	candidates, queued := queuedPrompt(rec)
	if queued {
		_, prompt = normalizeCandidates(candidates, &command)
	} else {
		_, prompt = normalizePrompt(rec.titleRecord, &command)
		candidates, _ = promptCandidates(rec.Message)
	}
	if !prompt && command == "" {
		return false
	}
	for _, c := range candidates {
		if strings.TrimSpace(c) == restoreNudge {
			return false
		}
	}
	return true
}

// queuedPrompt returns the candidates of a prompt Claude was given while a turn ran: an attachment
// record of type queued_command in prompt mode.
func queuedPrompt(rec turnRecord) ([]string, bool) {
	if s, _ := jsonString(rec.Type); s != "attachment" {
		return nil, false
	}
	var a struct {
		Type        json.RawMessage `json:"type"`
		CommandMode json.RawMessage `json:"commandMode"`
		Prompt      json.RawMessage `json:"prompt"`
	}
	if json.Unmarshal(rec.Attachment, &a) != nil {
		return nil, false
	}
	if t, _ := jsonString(a.Type); t != "queued_command" {
		return nil, false
	}
	if mode, _ := jsonString(a.CommandMode); mode != "prompt" {
		return nil, false
	}
	candidates, _ := contentCandidates(a.Prompt)
	return candidates, true
}
