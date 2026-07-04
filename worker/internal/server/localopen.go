package server

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
)

// openEventsHandler is the localhost open-session SSE endpoint (GET /local/sessions/events,
// server→client): the in-pod VS Code session-restore extension dials in as a long-lived subscriber
// and the worker pushes each open-session signal as one `data:` frame carrying {name,cwd} (D103).
// It mirrors notifyHandler exactly (flusher check, text/event-stream headers, Subscribe/defer
// Unsubscribe, a 20s keepalive ticker, ctx.Done unsubscribe), but reads runtime.OpenSignaler and
// marshals opensession.Signal — and is UNAUTHENTICATED (mounted only on the localhost mux, the bind
// is the boundary, D071). It is a DISTINCT channel from /notifications (WK-05): the open-session hub
// is a separate typed instance, so a controller forward never appears here and an open-session
// signal never appears on /notifications.
func openEventsHandler(rt *runtime.Runtime) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		flusher, ok := w.(http.Flusher)
		if !ok {
			writeInternal(w, "streaming unsupported")
			return
		}

		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-cache")
		w.Header().Set("Connection", "keep-alive")
		w.WriteHeader(http.StatusOK)
		flusher.Flush()

		sub := rt.OpenSession.Subscribe()
		defer rt.OpenSession.Unsubscribe(sub)
		slog.Info("open-session subscriber connected", "subscribers", rt.OpenSession.SubscriberCount())

		ticker := time.NewTicker(sseKeepaliveInterval)
		defer ticker.Stop()

		ctx := r.Context()
		shutdownC := rt.OpenSession.ShutdownC()
		for {
			select {
			case <-ctx.Done():
				slog.Info("open-session subscriber disconnected")
				return
			case <-shutdownC:
				// Worker shutdown broadcast: end the parked stream so graceful shutdown drains it
				// (parity with /notifications; http.Server.Shutdown does not cancel this request's context).
				slog.Info("open-session subscriber draining on shutdown")
				return
			case s := <-sub:
				payload, err := json.Marshal(s)
				if err != nil {
					slog.Error("marshal open-session signal", "error", err)
					continue
				}
				if _, err := fmt.Fprintf(w, "data: %s\n\n", payload); err != nil {
					slog.Error("write open-session signal", "error", err)
					return
				}
				flusher.Flush()
				slog.Info("open-session signal forwarded to subscriber", "name", s.Name)
			case <-ticker.C:
				if _, err := fmt.Fprint(w, ": keepalive\n\n"); err != nil {
					return
				}
				flusher.Flush()
			}
		}
	}
}
