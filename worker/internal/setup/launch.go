package setup

import (
	"fmt"
	"log/slog"
	"os"
	"strings"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/fleetmcp"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// Launch settle window: tmux new-session -d returns success the instant the detached
// session is created, so its exit code says nothing about whether Claude survived; a failed
// --resume exits within a fraction of a second and the session dies. Poll across this window
// (bailing the moment it dies) to tell a healthy launch from one that immediately collapsed.
const (
	launchSettleSeconds = 3.0
	launchPollSeconds   = 0.25
)

// clock abstracts monotonic time + sleep so the survival poll is deterministic in tests.
type clock interface {
	monotonic() float64
	sleep(seconds float64)
}

type realClock struct{ start time.Time }

func newRealClock() *realClock { return &realClock{start: time.Now()} }

func (c *realClock) monotonic() float64    { return time.Since(c.start).Seconds() }
func (c *realClock) sleep(seconds float64) { time.Sleep(time.Duration(seconds * float64(time.Second))) }

// Launcher carries the injectable seams for launching/resuming a NAMED Claude session. It is
// the low-level per-session launch primitive the session manager drives for start / restore.
// The zero value is not usable; build it with NewLauncher.
type Launcher struct {
	cfg *config.Config
	run wexec.Runner
	// tmuxAlive reports tmux session liveness (overridable in tests).
	tmuxAlive func(string) bool
	// tmuxAttached returns the set of tmux session names with a client attached (overridable in
	// tests); backs the daemon-side TmuxAttached seam the manager reads for the interactive status.
	tmuxAttached func() map[string]bool
	// tmuxPanePid reads the pid of a tmux session's first pane (overridable in tests); backs the
	// TmuxPanePid seam the manager's inbox delivery reads.
	tmuxPanePid func(string) (int, error)
	// newClock builds a fresh clock per survival poll (overridable in tests).
	newClock func() clock
	// surviveOverride, when set, replaces the survival-poll decision wholesale (tests).
	surviveOverride func() bool
}

// NewLauncher builds a Launcher wired to the production seams.
func NewLauncher(cfg *config.Config, run wexec.Runner) *Launcher {
	return &Launcher{
		cfg:          cfg,
		run:          run,
		tmuxAlive:    session.TmuxSessionAlive,
		tmuxAttached: session.AttachedTmuxSessions,
		tmuxPanePid:  session.TmuxPanePid,
		newClock:     func() clock { return newRealClock() },
	}
}

// TmuxAlive reports whether the named tmux session is alive (exposes the injectable seam to
// the session manager so it shares one liveness check).
func (l *Launcher) TmuxAlive(name string) bool { return l.tmuxAlive(name) }

// TmuxAttached reports whether the named tmux session currently has a client attached (the
// daemon-side attach detection the manager reads for the interactive unified status). It shares the
// same injectable seam idiom as TmuxAlive, so a test drives it without a real tmux server.
func (l *Launcher) TmuxAttached(name string) bool { return l.tmuxAttached()[name] }

// TmuxPanePid returns the pid of the named tmux session's first pane, where the launch line runs
// Claude (the same injectable seam idiom as TmuxAlive).
func (l *Launcher) TmuxPanePid(name string) (int, error) { return l.tmuxPanePid(name) }

func (l *Launcher) launchTmux(name, sessionID, cwd string, nudge session.Nudge, initialPrompt string) error {
	env := withHomeOverride(os.Environ(), l.cfg.Home)
	args := BuildClaudeCommand(name, sessionID, cwd, nudge, initialPrompt, fleetmcp.ConfigPath(l.cfg))
	_, err := l.run.Run(wexec.Spec{Args: args, Env: env})
	return err
}

// sessionSurvived reports whether the named tmux session is still alive after a short settle
// window, bailing the moment it dies. The clock is injectable so tests never sleep.
func (l *Launcher) sessionSurvived(name string, settle, poll float64) bool {
	if l.surviveOverride != nil {
		return l.surviveOverride()
	}
	clk := l.newClock()
	deadline := clk.monotonic() + settle
	for clk.monotonic() < deadline {
		if !l.tmuxAlive(name) {
			return false
		}
		clk.sleep(poll)
	}
	return l.tmuxAlive(name)
}

// prepareLaunchDir picks the tmux cd target for a launch and seeds the per-project trust flags for
// it — everything both launch entry points do between "we are going to launch" and the tmux spawn, so
// the optimistic SpawnSession keeps every pre-launch step the blocking LaunchSession does.
//
// Launch-time existence resilience (D091): the manager resolves the cwd, but the resolved dir may be
// stale/deleted (a manifest cwd that was renamed, a recorded cwd whose project was removed). Rather
// than brick the env at the launch-claude step, a MISSING resolved dir degrades to a fallback —
// cfg.WorkRoot if it exists, else cfg.Home — and launches there with a loud warning. The fallback is
// strictly local: it changes ONLY the tmux cd target, never the manager's seeded/recorded cwd (which
// stays the original resolved value, D081).
//
// V21: the trust flags are seeded for the CHOSEN launch cwd before launching so a session in a
// non-default cwd never stalls at Claude's folder-trust dialog. Best-effort by construction (D138):
// SeedProjectTrust routes through the locked-atomic merge helper, which logs its own
// contention/corrupt/write failures and never blocks the launch (the default cwd is already seeded by
// SeedLauncherConfig at setup time; the trust seed is an unattended-launch convenience).
func (l *Launcher) prepareLaunchDir(name, cwd string) string {
	launchDir := cwd
	if cwdMissing(launchDir) {
		fallback := l.cfg.WorkRoot
		if cwdMissing(fallback) {
			fallback = l.cfg.Home
		}
		slog.Warn("resolved launch cwd does not exist; launching Claude in fallback dir",
			"session", name, "cwd", cwd, "fallback", fallback)
		launchDir = fallback
	}
	SeedProjectTrust(l.cfg, launchDir)
	return launchDir
}

// SpawnSession launches the named session FRESH in tmux and returns as soon as tmux has spawned it —
// the first half of the manager's OPTIMISTIC create path. It does everything LaunchSession does BEFORE
// the survival poll (skip-if-alive, the D091 cwd-existence fallback, the V21 trust seed, the tmux
// new-session) and none of the WAITING, so a create no longer pays the ~3 s settle window before the
// pane appears. A returned error means the tmux SPAWN itself failed (the create's one hard failure);
// whether Claude then survives is decided by AwaitSurvival on the manager's background watch. It never
// resumes and so never needs the resume->fresh fallback: a create always launches fresh.
//
// A non-empty initialPrompt rides the launch as the fresh session's first user turn (BuildClaudeCommand's
// positional prompt). It is consumed here and nowhere recorded, so it is one-shot by construction.
func (l *Launcher) SpawnSession(name, cwd, initialPrompt string) error {
	if l.tmuxAlive(name) {
		slog.Info("tmux session already running; leaving it", "session", name)
		return nil
	}
	launchDir := l.prepareLaunchDir(name, cwd)
	slog.Info("launching Claude in tmux", "session", name, "mode", "fresh", "cwd", launchDir)
	return l.launchTmux(name, "", launchDir, session.NudgeNone, initialPrompt)
}

// AwaitSurvival blocks for the launch-settle window and reports whether the named session is still
// alive at the end of it (bailing the moment it dies) — the second half of SpawnSession, run on the
// manager's background watch rather than in the create's request path. It is the SAME poll
// LaunchSession blocks on; it just never relaunches, because a fresh Claude that collapses is a death
// to reap, not a resume to fall back from.
func (l *Launcher) AwaitSurvival(name string) bool {
	return l.sessionSurvived(name, launchSettleSeconds, launchPollSeconds)
}

// LaunchSession starts (or resumes) the named Claude session in tmux in the resolved cwd (the
// launch cd target), skipping when it is already alive: resume -> survival-poll -> fresh-fallback ->
// raise. An empty sessionID launches fresh. A non-resumable id falls back to a fresh launch (D049).
// It BLOCKS through the survival poll and is the primitive the boot restore drives (the create
// path takes the optimistic SpawnSession + AwaitSurvival split instead).
//
// nudge asks for a restore prompt as the resumed session's initial turn. It rides the RESUME
// alone: the fresh fallback below relaunches a session whose transcript could not be resumed, and
// telling that model to carry on with a conversation it does not have would be a lie. It takes no
// initial prompt: a create's first instruction is consumed by that create's spawn, so neither the
// restore nor the fresh fallback can replay one.
func (l *Launcher) LaunchSession(name, sessionID, cwd string, nudge session.Nudge) error {
	if l.tmuxAlive(name) {
		slog.Info("tmux session already running; leaving it", "session", name)
		return nil
	}

	launchDir := l.prepareLaunchDir(name, cwd)

	if sessionID != "" {
		slog.Info("launching Claude in tmux", "session", name, "mode", "resume", "cwd", launchDir, "nudge", nudge)
	} else {
		slog.Info("launching Claude in tmux", "session", name, "mode", "fresh", "cwd", launchDir)
	}
	if err := l.launchTmux(name, sessionID, launchDir, nudge, ""); err != nil {
		return err
	}
	if l.sessionSurvived(name, launchSettleSeconds, launchPollSeconds) {
		return nil
	}

	// A --resume of a non-resumable session exits immediately and the detached tmux session
	// dies. Fall back to a fresh session — D049's "resume if possible, else fresh".
	if sessionID != "" {
		slog.Warn("resume did not survive; relaunching Claude fresh", "session", name, "id", sessionID)
		if err := l.launchTmux(name, "", launchDir, session.NudgeNone, ""); err != nil {
			return err
		}
		if l.sessionSurvived(name, launchSettleSeconds, launchPollSeconds) {
			return nil
		}
	}

	return fmt.Errorf("Claude tmux session %q did not survive launch", name)
}

func withHomeOverride(env []string, home string) []string {
	out := make([]string, 0, len(env)+1)
	for _, kv := range env {
		if strings.HasPrefix(kv, "HOME=") {
			continue
		}
		out = append(out, kv)
	}
	return append(out, "HOME="+home)
}
