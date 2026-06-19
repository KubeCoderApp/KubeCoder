package setup

import (
	"fmt"
	"log/slog"
	"os"
	"strings"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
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

// Launcher carries the injectable seams for the claude launch lifecycle. The zero value is
// not usable; build it with NewLauncher.
type Launcher struct {
	cfg *config.Config
	run wexec.Runner
	// tmuxAlive reports tmux session liveness (overridable in tests).
	tmuxAlive func(string) bool
	// readRecord reads the session record (overridable in tests).
	readRecord func(workRoot string) session.Record
	// newClock builds a fresh clock per survival poll (overridable in tests).
	newClock func() clock
	// surviveOverride, when set, replaces the survival-poll decision wholesale (tests).
	surviveOverride func() bool
}

// NewLauncher builds a Launcher wired to the production seams.
func NewLauncher(cfg *config.Config, run wexec.Runner) *Launcher {
	return &Launcher{
		cfg:        cfg,
		run:        run,
		tmuxAlive:  session.TmuxSessionAlive,
		readRecord: session.ReadRecord,
		newClock:   func() clock { return newRealClock() },
	}
}

func (l *Launcher) launchTmux(sessionID string) error {
	env := append(os.Environ(), "HOME="+l.cfg.Home)
	// Replace any existing HOME with the override (the last value wins in exec, but keep tidy).
	env = withHomeOverride(env, l.cfg.Home)
	return l.run.Run(wexec.Spec{Args: BuildClaudeCommand(l.cfg, sessionID), Env: env})
}

// sessionSurvived reports whether the tmux session is still alive after a short settle
// window, bailing the moment it dies. The clock is injectable so tests never sleep.
func (l *Launcher) sessionSurvived(settle, poll float64) bool {
	if l.surviveOverride != nil {
		return l.surviveOverride()
	}
	clk := l.newClock()
	deadline := clk.monotonic() + settle
	for clk.monotonic() < deadline {
		if !l.tmuxAlive(session.TmuxSession) {
			return false
		}
		clk.sleep(poll)
	}
	return l.tmuxAlive(session.TmuxSession)
}

// LaunchClaude starts (or resumes) Claude in tmux from cwd, skipping when the session is
// already alive: resume -> survival-poll -> fresh-fallback -> raise.
func (l *Launcher) LaunchClaude() error {
	if l.tmuxAlive(session.TmuxSession) {
		slog.Info("tmux session already running; leaving it", "session", session.TmuxSession)
		return nil
	}

	rec := l.readRecord(l.cfg.WorkRoot)
	sid := rec.SessionId
	if sid != "" {
		slog.Info("launching Claude in tmux", "mode", "resume")
	} else {
		slog.Info("launching Claude in tmux", "mode", "fresh")
	}
	if err := l.launchTmux(sid); err != nil {
		return err
	}
	if l.sessionSurvived(launchSettleSeconds, launchPollSeconds) {
		return nil
	}

	// A --resume of a non-resumable session exits immediately and the detached tmux session
	// dies. Fall back to a fresh session — D049's "resume if possible, else fresh".
	if sid != "" {
		slog.Warn("resume did not survive; relaunching Claude fresh", "session", sid)
		if err := l.launchTmux(""); err != nil {
			return err
		}
		if l.sessionSurvived(launchSettleSeconds, launchPollSeconds) {
			return nil
		}
	}

	return fmt.Errorf("Claude tmux session %q did not survive launch", session.TmuxSession)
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
