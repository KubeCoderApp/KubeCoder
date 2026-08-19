package server

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/setupprogress"
)

// setupPhaseFrame is the JSON body of one setup-progress SSE frame. It is a handler-local,
// worker-internal shape (NOT a kubecoder-contracts wire type, like the open-session signal): the
// controller never sees this channel.
type setupPhaseFrame struct {
	Phase setupprogress.Phase `json:"phase"`
}

// setupEventsHandler is the localhost advisory-setup progress SSE endpoint (GET /local/setup/events,
// server→client, slice 155): the in-pod VS Code extension dials in and learns whether the advisory
// setup sequence is still running and, when it stops, that it has.
//
// It frames a LEVEL, not an event: the current phase goes out as the first frame on every
// connection, so a client that connects after the transition learns it just the same — nothing
// sequences VS Code's activation against the setup goroutines, so late is the ordinary case. The
// transition itself then arrives as a second frame, at most once. The phase the hub reports flips
// only once the controller has ACKNOWLEDGED holding the sequence's final status, on surface-③
// POST /setup/final-ack — which orders a consumer's read behind the controller genuinely holding
// the data rather than behind a response already written to the wire.
//
// It mirrors openEventsHandler (flusher check, text/event-stream headers, Subscribe/defer
// Unsubscribe, a 20s keepalive ticker, ctx.Done and shutdown-drain arms) and is UNAUTHENTICATED the
// same way: mounted only on the localhost mux, where the bind is the boundary (D071). Its hub is a
// third typed instance, so a phase can never appear on /local/sessions/events or /notifications.
func setupEventsHandler(rt *runtime.Runtime) http.HandlerFunc {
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

		// Subscribing returns the phase and the channel together, so the transition can neither be
		// missed between the two nor delivered twice.
		phase, sub := rt.SetupProgress.Subscribe()
		defer rt.SetupProgress.Unsubscribe(sub)
		slog.Info("setup-progress subscriber connected", "subscribers", rt.SetupProgress.SubscriberCount(), "phase", string(phase))
		if !writeSetupPhase(w, flusher, phase) {
			return
		}

		ticker := time.NewTicker(sseKeepaliveInterval)
		defer ticker.Stop()

		ctx := r.Context()
		shutdownC := rt.SetupProgress.ShutdownC()
		for {
			select {
			case <-ctx.Done():
				slog.Info("setup-progress subscriber disconnected")
				return
			case <-shutdownC:
				// Worker shutdown broadcast: end the parked stream so graceful shutdown drains it
				// (parity with the other two SSE handlers; http.Server.Shutdown does not cancel this
				// request's context).
				slog.Info("setup-progress subscriber draining on shutdown")
				return
			case p := <-sub:
				if !writeSetupPhase(w, flusher, p) {
					return
				}
			case <-ticker.C:
				if _, err := fmt.Fprint(w, ": keepalive\n\n"); err != nil {
					return
				}
				flusher.Flush()
			}
		}
	}
}

// writeSetupPhase writes one phase frame and flushes it, reporting whether the stream survived (a
// write error means the client is gone → end the handler).
func writeSetupPhase(w http.ResponseWriter, flusher http.Flusher, phase setupprogress.Phase) bool {
	payload, err := json.Marshal(setupPhaseFrame{Phase: phase})
	if err != nil {
		slog.Error("marshal setup-progress frame", "error", err)
		return false
	}
	if _, err := fmt.Fprintf(w, "data: %s\n\n", payload); err != nil {
		slog.Error("write setup-progress frame", "error", err)
		return false
	}
	flusher.Flush()
	return true
}
