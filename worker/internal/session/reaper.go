package session

import (
	"context"
	"log/slog"
	"time"
)

// ViewerReapInterval is how often the phantom-attach reaper samples the attached tmux clients. It
// matches the extension's reporting heartbeat, so a client that goes silent is detached within
// ViewerGrace + one tick of the disconnect. A fixed constant, like the grace window itself.
const ViewerReapInterval = 5 * time.Second

// Reaper detaches the tmux clients that no longer have a VS Code viewer behind them: on a tunnel
// disconnect neither a reload nor a process exit happens, so the ptyHost keeps the `tmux attach`
// running and the client stays attached indefinitely — `kc session status` reports Connected, the
// reconnect picker hides the session, and a bare `kc session` in that cwd creates a duplicate instead
// of reconnecting. The extension going quiet IS the signal: the worker cannot passively tell a live
// viewer from an orphan, so a connected window claims its panels continuously and silence past the
// grace window is what a departed viewer looks like.
//
// A client is detached only when all three hold: it is a ptyHost descendant (the jurisdiction fence),
// it was adopted (some window claimed it at least once), and it has been unclaimed for at least
// ViewerGrace. Everything else is left alone — with no reports arriving nothing is ever adopted, so
// the worker half is inert until the extension ships.
//
// A reap disposes the VS Code panel behind the client: the detach makes `tmux attach` exit and that
// process IS the panel. That is the accepted cost, not a defect — the tmux session, the agent and the
// scrollback are untouched by a detach, so reopening the session returns the operator to it.
type Reaper struct {
	presence *ViewerPresence
	interval time.Duration
	// clients samples the attached tmux clients, propagating a failure to see them.
	clients func() ([]tmuxClient, error)
	// jurisdiction classifies candidate client pids against the ptyHost fence.
	jurisdiction func(pids []int) map[int]bool
	// detach detaches one client by its tmux client name.
	detach func(name string) error
}

// NewReaper builds the reaper over the claim table the localhost POST /local/viewers route writes —
// the SAME instance, or it would read claims nobody makes. The three outward seams default to the
// production ones (real tmux, a real /proc); in-package tests set them, and the interval, directly.
func NewReaper(presence *ViewerPresence) *Reaper {
	return &Reaper{
		presence:     presence,
		interval:     ViewerReapInterval,
		clients:      listTmuxClients,
		jurisdiction: ptyHostDescendants,
		detach:       detachTmuxClient,
	}
}

// Run ticks the reaper until ctx is cancelled. It is started from main.go on the shared background
// context, which serveLoop cancels ahead of the listener drain.
func (r *Reaper) Run(ctx context.Context) {
	ticker := time.NewTicker(r.interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			r.tick()
		}
	}
}

// tick reaps one round. The order is load-bearing: the live client set prunes the claim table before
// anything is judged unclaimed (a claim must not outlive the client it named), and the /proc scan
// runs only once there is a candidate — so the steady-state cost of the reaper is one
// `tmux list-clients`, and nothing at all while no window has ever reported.
func (r *Reaper) tick() {
	if r.presence.Empty() {
		return
	}
	clients, err := r.clients()
	if err != nil {
		// Reap nothing when it cannot see: a failed query is not evidence that a client is gone. It
		// is not logged — this is a background loop on a 5 s tick, and a broken tmux is already loud
		// everywhere else in the worker.
		return
	}
	live := make([]int, 0, len(clients))
	for _, c := range clients {
		live = append(live, c.pid)
	}
	r.presence.Retain(live)

	unclaimed := r.presence.Unclaimed()
	if len(unclaimed) == 0 {
		return
	}
	silent := make(map[int]bool, len(unclaimed))
	for _, pid := range unclaimed {
		silent[pid] = true
	}

	inJurisdiction := r.jurisdiction(unclaimed)
	for _, c := range clients {
		if !silent[c.pid] || !inJurisdiction[c.pid] {
			continue
		}
		if err := r.detach(c.name); err != nil {
			slog.Warn("failed to detach a tmux client no VS Code window is showing", "client", c.name, "session", c.session, "error", err)
			continue
		}
		slog.Info("detached a tmux client no VS Code window is showing", "client", c.name, "session", c.session, "pid", c.pid)
	}
}
