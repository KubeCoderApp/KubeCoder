package session

import (
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
)

// DeriveLastActivity answers "when did this INTERACTIVE session last see a message?" from the
// RECORDS in its conversation transcript — the newest `timestamp` carried by a record in the file's
// bounded tail window, read through the shared scanTranscriptTail (summary.go), which locates the
// file from the session's recorded sessionId + absolute cwd via the one transcriptPath (D041). The
// registry's stored lastActivityAt is written from the SessionStart hook's wall-clock at hook-fire
// (setup.hookScript, registered on SessionStart alone), so it tracks starts/resumes, not the
// messages in between — hence the derivation.
//
// WHY NOT THE FILE'S mtime (this was tried, deployed, and falsified — do not go back):
// Claude Code writes its own UNTIMESTAMPED bookkeeping records to the same transcript, so the
// file's mtime tracks those writes as well as real turns. Live against prd, a resume with no new
// message at all appended a `bridge-session` line and moved lastActivityAt 58s forward, twice
// (KubeCoderSpecs/handovers/087_live_findings.md §3) — and a deploy resumes every session, so every
// session reported last-activity ~= deploy time. It is not merely resume-fragile: measured across
// the 5,939 live transcripts under ~/.claude/projects, 95% of them END on an untimestamped
// bookkeeping line, and mtime ran up to 22h later than the last real message on an idle session —
// exactly the session an operator asks "when was this last active?" about.
//
// THE DISCRIMINATOR IS THE `timestamp` FIELD, NOT A LIST OF TYPE NAMES. Across all 5,939
// transcripts (716,201 timestamped records) the split is total and clean: every message-ish record
// (`assistant`, `user`, `progress`, `attachment`, `queue-operation`, `system`, `pr-link`) carries a
// `timestamp`, every bookkeeping record (13 types: `last-prompt`, `ai-title`, `mode`,
// `permission-mode`, `bridge-session`, `agent-setting`, `agent-name`, `custom-title`, `started`,
// `result`, `agent-color`, `fork-context-ref`, `worktree-state`) carries none, and NO type ever
// appears both ways. An allow/deny-list of type names would go stale the next time Claude Code adds
// a type; the presence of a parseable timestamp does not. Every record that carries one is counted,
// including a sidechain (subagent) turn: a session running a subagent is genuinely active, and
// reporting it idle mid-Task is the same defect in a smaller costume.
//
// It takes the NEWEST timestamp in the window, not the last record's: records are not ordered by
// timestamp (328/386 sampled transcripts have a non-monotonic sequence, and in 4 of them the final
// timestamped record is not the newest). Scanning for the max costs nothing over a scan we already
// run, and cannot be fooled by an out-of-order write.
//
// fallback is returned whenever no last-message instant is resolvable. Every case is NORMAL, none
// is an error:
//   - an empty sessionId — the standard state on the optimistic create path (D157): the row is
//     persisted before the SessionStart hook can report, so the id arrives later on the fold;
//   - a transcript that does not exist or cannot be read;
//   - a transcript whose tail window holds NO timestamped record. This is reachable, not
//     theoretical: 73% of live transcripts exceed the 128 KB window, and in 1 of 80 sampled large
//     files the window held only bookkeeping (one giant preceding record ate the rest).
//
// Like the summarizer's, the contract is deliberately forgiving: it never errors and never panics.
// The read is on-demand and bounded by summaryTailBytes — nothing is retried, cached, or watched —
// and the caller is responsible for making it OFF the manager mutex (WK-08).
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
// summarizer seam (summary.go): it lets the enrich paths derive the field while tests inject a fake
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
