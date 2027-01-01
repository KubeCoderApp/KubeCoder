package server

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
)

// sseKeepaliveInterval is the cadence of SSE keepalive comments. It holds the long-lived
// controller connection open through idle periods without flooding (Claude tool calls are
// infrequent).
const sseKeepaliveInterval = 20 * time.Second

// notifyHandler is the SSE notification endpoint (surface ③, server→client): the controller
// dials in as a long-lived subscriber and the worker pushes each forward as one `data:` frame.
// It registers a subscriber on the hub, streams forwards + periodic keepalive comments, and
// unregisters + returns cleanly when the client disconnects (request context done). Delivery is
// best-effort — a forward produced with no subscriber connected is dropped by the hub (no
// buffering/replay). The route is wrapped in requireToken by server.New, so this handler runs
// only for an authenticated request.
func notifyHandler(rt *runtime.Runtime) http.HandlerFunc {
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

		sub := rt.Notifier.Subscribe()
		defer rt.Notifier.Unsubscribe(sub)
		slog.Info("notification subscriber connected", "subscribers", rt.Notifier.SubscriberCount())

		ticker := time.NewTicker(sseKeepaliveInterval)
		defer ticker.Stop()

		ctx := r.Context()
		shutdownC := rt.Notifier.ShutdownC()
		for {
			select {
			case <-ctx.Done():
				slog.Info("notification subscriber disconnected")
				return
			case <-shutdownC:
				// Worker shutdown broadcast: end the parked stream so graceful shutdown drains it
				// (http.Server.Shutdown does not cancel this request's context).
				slog.Info("notification subscriber draining on shutdown")
				return
			case f := <-sub:
				payload, err := json.Marshal(f)
				if err != nil {
					slog.Error("marshal notification forward", "error", err)
					continue
				}
				if _, err := fmt.Fprintf(w, "data: %s\n\n", payload); err != nil {
					slog.Error("write notification forward", "error", err)
					return
				}
				flusher.Flush()
				slog.Info("notification forwarded to subscriber", "kind", f.Kind)
			case <-ticker.C:
				if _, err := fmt.Fprint(w, ": keepalive\n\n"); err != nil {
					return
				}
				flusher.Flush()
			}
		}
	}
}
