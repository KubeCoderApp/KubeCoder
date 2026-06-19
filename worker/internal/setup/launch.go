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

// Launcher carries the injectable seams for launching/resuming a NAMED Claude session. It is
// the low-level per-session launch primitive the session manager drives for start / clear /
// restore. The zero value is not usable; build it with NewLauncher.
type Launcher struct {
	cfg *config.Config
	run wexec.Runner
	// tmuxAlive reports tmux session liveness (overridable in tests).
	tmuxAlive func(string) bool
	// newClock builds a fresh clock per survival poll (overridable in tests).
	newClock func() clock
	// surviveOverride, when set, replaces the survival-poll decision wholesale (tests).
	surviveOverride func() bool
}

// NewLauncher builds a Launcher wired to the production seams.
func NewLauncher(cfg *config.Config, run wexec.Runner) *Launcher {
	return &Launcher{
		cfg:       cfg,
		run:       run,
		tmuxAlive: session.TmuxSessionAlive,
		newClock:  func() clock { return newRealClock() },
	}
}

// TmuxAlive reports whether the named tmux session is alive (exposes the injectable seam to
// the session manager so it shares one liveness check).
func (l *Launcher) TmuxAlive(name string) bool { return l.tmuxAlive(name) }

func (l *Launcher) launchTmux(name, sessionID string) error {
	env := withHomeOverride(os.Environ(), l.cfg.Home)
	env = append(env, session.EnvVarSessionName+"="+name)
	return l.run.Run(wexec.Spec{Args: BuildClaudeCommand(l.cfg, name, sessionID), Env: env})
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

// LaunchSession starts (or resumes) the named Claude session in tmux, skipping when it is
// already alive: resume -> survival-poll -> fresh-fallback -> raise. An empty sessionID
// launches fresh. A non-resumable id falls back to a fresh launch (D049).
func (l *Launcher) LaunchSession(name, sessionID string) error {
	if l.tmuxAlive(name) {
		slog.Info("tmux session already running; leaving it", "session", name)
		return nil
	}

	if sessionID != "" {
		slog.Info("launching Claude in tmux", "session", name, "mode", "resume")
	} else {
		slog.Info("launching Claude in tmux", "session", name, "mode", "fresh")
	}
	if err := l.launchTmux(name, sessionID); err != nil {
		return err
	}
	if l.sessionSurvived(name, launchSettleSeconds, launchPollSeconds) {
		return nil
	}

	// A --resume of a non-resumable session exits immediately and the detached tmux session
	// dies. Fall back to a fresh session — D049's "resume if possible, else fresh".
	if sessionID != "" {
		slog.Warn("resume did not survive; relaunching Claude fresh", "session", name, "id", sessionID)
		if err := l.launchTmux(name, ""); err != nil {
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
