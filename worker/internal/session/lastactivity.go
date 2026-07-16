package session

import (
	"os"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
)

// DeriveLastActivity answers "when did this INTERACTIVE session last see a message?" from the
// mtime of its conversation transcript — the file Claude appends to on every turn, located from the
// session's recorded sessionId + absolute cwd through the one shared transcriptPath (D041). That
// mtime is a cheap on-disk signal that tracks the conversation itself; the registry's stored
// lastActivityAt is written from the SessionStart hook's wall-clock at hook-fire (setup.hookScript,
// registered on SessionStart alone), so it tracks starts/resumes, not the messages in between.
//
// fallback is returned whenever no transcript is resolvable. Both cases are NORMAL, neither is an
// error:
//   - an empty sessionId — the standard state on the optimistic create path (D157): the row is
//     persisted before the SessionStart hook can report, so the id arrives later on the fold;
//   - a transcript that does not exist or cannot be stat-ed.
//
// Like the summarizer's, the contract is deliberately forgiving: it never errors and never panics.
// The stat is on-demand and cheap — nothing is retried, cached, or watched, and the caller is
// responsible for making it OFF the manager mutex (WK-08).
//
// A transcript mtime OLDER than the fallback is returned as-is, not clamped: a session resumed just
// now whose last message predates the resume genuinely was last active at that message, and the
// field means the last message.
func DeriveLastActivity(home, sessionId, cwd string, fallback time.Time) time.Time {
	if sessionId == "" {
		return fallback
	}
	info, err := os.Stat(transcriptPath(home, sessionId, cwd))
	if err != nil {
		return fallback
	}
	return info.ModTime().UTC()
}

// lastActivityDeriver is the manager's injectable seam over DeriveLastActivity, mirroring the
// summarizer seam (summary.go): it lets the enrich paths derive the field while tests inject a fake
// that never stats a real file. The production implementation is transcriptActivity.
type lastActivityDeriver interface {
	// LastActivity returns the instant of the session's last conversation message, or fallback when
	// no transcript is resolvable. It never errors and never panics.
	LastActivity(sessionId, cwd string, fallback time.Time) time.Time
}

// transcriptActivity is the production lastActivityDeriver: DeriveLastActivity rooted at the
// config's Home. It holds no state beyond that root — the derivation is a pure on-demand stat.
type transcriptActivity struct {
	home string
}

// newTranscriptActivity builds the production deriver rooted at the config's Home.
func newTranscriptActivity(cfg *config.Config) *transcriptActivity {
	return &transcriptActivity{home: cfg.Home}
}

// LastActivity derives the session's last-message instant from its transcript's mtime.
func (a *transcriptActivity) LastActivity(sessionId, cwd string, fallback time.Time) time.Time {
	return DeriveLastActivity(a.home, sessionId, cwd, fallback)
}
