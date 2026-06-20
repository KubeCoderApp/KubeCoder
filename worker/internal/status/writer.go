// Package status writes the per-env ZFS status file (R5, D034).
//
// The worker keeps a small JSON status file on the env's persisted storage that the
// controller reads for its archival reconcile (it never calls the worker for this — D002).
// It carries the current phase, session id, and tunnel state. Written atomically (tmp +
// rename) on a timer so a controller read never sees a partial file.
package status

import (
	"context"
	"encoding/json"
	"log/slog"
	"os"
	"path/filepath"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
)

// WriteInterval is the status-file write cadence.
const WriteInterval = 15 * time.Second

type tunnelView struct {
	State string  `json:"state"`
	URL   *string `json:"url"`
}

type snapshot struct {
	EnvID          string                 `json:"envId"`
	Phase          string                 `json:"phase"`
	SessionID      *string                `json:"sessionId"`
	SessionState   string                 `json:"sessionState"`
	LastActivityAt *string                `json:"lastActivityAt"`
	Tunnel         tunnelView             `json:"tunnel"`
	Setup          *contracts.SetupStatus `json:"setup,omitempty"`
	UpdatedAt      string                 `json:"updatedAt"`
}

// Writer renders + persists the status file for a runtime.
type Writer struct {
	rt   *runtime.Runtime
	path string
	// Now supplies the updatedAt timestamp; overridable in tests.
	Now func() time.Time
}

// NewWriter builds a Writer for the given runtime.
func NewWriter(rt *runtime.Runtime) *Writer {
	return &Writer{rt: rt, path: rt.Config.StatusFile, Now: time.Now}
}

func (w *Writer) snapshot() snapshot {
	claude := w.rt.ClaudeCode.Status()
	tunnel := w.rt.CodeTunnel.Status()
	phase := w.rt.SetupReport().Phase

	var sessionID *string
	if claude.SessionId != nil {
		sessionID = claude.SessionId
	}
	var lastActivity *string
	if claude.LastActivityAt != nil {
		s := claude.LastActivityAt.Format(time.RFC3339Nano)
		lastActivity = &s
	}
	return snapshot{
		EnvID:          w.rt.Config.Env.EnvId,
		Phase:          phase,
		SessionID:      sessionID,
		SessionState:   claude.SessionState,
		LastActivityAt: lastActivity,
		Tunnel:         tunnelView{State: string(tunnel.State), URL: tunnel.Url},
		Setup:          w.rt.SetupSnapshot(),
		UpdatedAt:      w.Now().UTC().Format(time.RFC3339Nano),
	}
}

// WriteOnce renders the snapshot and writes it atomically (tmp file + rename).
func (w *Writer) WriteOnce() error {
	if err := os.MkdirAll(filepath.Dir(w.path), 0o755); err != nil {
		return err
	}
	data, err := json.MarshalIndent(w.snapshot(), "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')
	tmp := w.path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, w.path)
}

// Run writes the status file on each tick until ctx is cancelled; errors are swallowed
// (best-effort). It is stopped as part of the graceful shutdown so run() returns cleanly and
// -race sees no teardown-time write while the SIGTERM flip persists the registry.
func (w *Writer) Run(ctx context.Context, interval time.Duration) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		if err := w.WriteOnce(); err != nil {
			slog.Error("failed to write status file", "error", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// Start launches Run in a goroutine at the default cadence, stopping when ctx is cancelled.
func (w *Writer) Start(ctx context.Context) {
	go w.Run(ctx, WriteInterval)
}
