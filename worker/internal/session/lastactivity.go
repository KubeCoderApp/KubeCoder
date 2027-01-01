package session

import (
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
)

// DeriveLastActivity answers "when did this INTERACTIVE session last see a message?" from the
// RECORDS in its conversation transcript — the newest `timestamp` carried by a record in the file's
// bounded tail window, read through scanTranscriptTail (transcript.go), which locates the
// file from the session's recorded sessionId + absolute cwd via the one transcriptPath (D041). The
// registry's stored lastActivityAt is the LAST FOLDED derivation where a turn boundary has landed
// one (Manager.FoldDisplayFields) and the create/restore seed replaced by the SessionStart hook's
// wall-clock where none has — a durable copy of this derivation's own result, never its source.
// Every surface derives per call regardless, and falls back to the row only where nothing resolves.
//
// Never the file's mtime (D164): Claude Code writes its own UNTIMESTAMPED bookkeeping records to
// the same transcript, so mtime tracks those writes as well as real turns and a resume alone moves
// the field.
//
// THE DISCRIMINATOR IS THE `timestamp` FIELD, NOT A LIST OF TYPE NAMES. Every message-ish record
// (`assistant`, `user`, `attachment`, `queue-operation`, `system`, `progress`, `pr-link`) carries a
// `timestamp`; the bookkeeping types (`last-prompt`, `ai-title`, `mode`, `permission-mode`,
// `bridge-session`, `agent-setting`, `agent-name`, `custom-title`, `agent-color`, `worktree-state`)
// carry none; and no type appears both ways. An allow/deny-list of type names would go stale the
// next time Claude Code adds a type; the presence of a parseable timestamp does not.
//
// SUBAGENT (sidechain) turns do not reach this derivation at all: Claude writes them to SEPARATE
// files, <encoded-cwd>/<session-uuid>/subagents/agent-*.jsonl, which transcriptPath never resolves
// to. The field therefore tracks the session's MAIN-THREAD conversation.
//
// It takes the NEWEST timestamp in the window, not the last record's: records are not ordered by
// timestamp on disk. Scanning for the max costs nothing over a scan we already run, and cannot be
// fooled by an out-of-order write.
//
// fallback is returned whenever no last-message instant is resolvable. Every case is NORMAL, none
// is an error:
//   - an empty sessionId — the standard state on the optimistic create path (D157): the row is
//     persisted before the SessionStart hook can report, so the id arrives later on the fold;
//   - a transcript that does not exist or cannot be read;
//   - a transcript whose tail window holds no timestamped record — reachable, not theoretical, on a
//     transcript that outgrows the window.
//
// Like the title deriver's, the contract is deliberately forgiving: it never errors and never
// panics. The read is on-demand and bounded by transcriptTailBytes — nothing is retried, cached,
// or watched — and the caller is responsible for making it OFF the manager mutex (WK-08).
//
// A last-message instant OLDER than the fallback is returned as-is, not clamped: a session resumed
// just now whose last message predates the resume genuinely was last active at that message, and
// the field means the last message.
func DeriveLastActivity(home, sessionId, cwd string, fallback time.Time) time.Time {
	if ts, ok := lastMessageAt(home, sessionId, cwd); ok {
		return ts
	}
	return fallback
}

// lastMessageAt returns the newest instant carried by a record in the transcript's bounded tail
// window, and whether one was found at all. A record with no `timestamp` (bookkeeping) or an
// unparseable one is skipped, so a miss is reported as ok=false rather than a zero time — which is
// what keeps "no timestamped record in the window" a fallback instead of a 0001-01-01 answer.
func lastMessageAt(home, sessionId, cwd string) (time.Time, bool) {
	var newest time.Time
	found := false
	scanTranscriptTail(home, sessionId, cwd, func(rec transcriptRecord) {
		// Claude writes RFC3339 with milliseconds, always Z (uniform across all 716,201 live
		// timestamps). Parsing RFC3339 rather than that exact layout costs nothing and keeps a
		// zone-qualified or sub-millisecond stamp readable if Claude ever writes one.
		ts, err := time.Parse(time.RFC3339, rec.Timestamp)
		if err != nil {
			return
		}
		if !found || ts.After(newest) {
			newest = ts
			found = true
		}
	})
	return newest.UTC(), found
}

// lastActivityDeriver is the manager's injectable seam over DeriveLastActivity, mirroring the
// TitleDeriver seam (title.go): it lets the enrich paths derive the field while tests inject a fake
// that never stats a real file. The production implementation is transcriptActivity.
type lastActivityDeriver interface {
	// LastActivity returns the instant of the session's last conversation message, or fallback when
	// no transcript is resolvable. It never errors and never panics.
	LastActivity(sessionId, cwd string, fallback time.Time) time.Time
}

// transcriptActivity is the production lastActivityDeriver: DeriveLastActivity rooted at the
// config's Home. It holds no state beyond that root — the derivation is a pure on-demand read.
type transcriptActivity struct {
	home string
}

// newTranscriptActivity builds the production deriver rooted at the config's Home.
func newTranscriptActivity(cfg *config.Config) *transcriptActivity {
	return &transcriptActivity{home: cfg.Home}
}

// LastActivity derives the session's last-message instant from its transcript's message records.
func (a *transcriptActivity) LastActivity(sessionId, cwd string, fallback time.Time) time.Time {
	return DeriveLastActivity(a.home, sessionId, cwd, fallback)
}
