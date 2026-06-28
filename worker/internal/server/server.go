// Package server builds the worker control API (surface ③) as a net/http mux.
//
// /healthz and /readyz are unauthenticated (k8s probes); /readyz is the load-bearing
// env-ready signal and is 503 until setup completes. /status and the capability endpoints
// require the per-env bearer token. See KubeCoderSpecs/api/worker-api.md.
package server

import (
	"encoding/json"
	"net/http"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/problem"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// New builds the surface ③ handler for the given runtime.
func New(rt *runtime.Runtime) http.Handler {
	mux := http.NewServeMux()
	token := rt.Config.ControlToken

	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
	})

	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, _ *http.Request) {
		report := rt.SetupReport()
		status := http.StatusOK
		if !report.Ready {
			status = http.StatusServiceUnavailable
		}
		writeJSON(w, status, report)
	})

	mux.HandleFunc("GET /status", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, contracts.WorkerStatus{
			EnvId:      rt.Config.Env.EnvId,
			Phase:      rt.SetupReport().Phase,
			ClaudeCode: rt.ClaudeCode.Status(),
			CodeTunnel: rt.CodeTunnel.Status(),
			Setup:      rt.SetupSnapshot(),
		})
	}))

	mux.HandleFunc("GET /capabilities/claude-code", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, rt.ClaudeCode.Status())
	}))

	mux.HandleFunc("GET /capabilities/code-tunnel", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		if !requireTunnelEnabled(w, rt) {
			return
		}
		writeJSON(w, http.StatusOK, rt.CodeTunnel.Status())
	}))

	mux.HandleFunc("POST /capabilities/code-tunnel/start", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		if !requireTunnelEnabled(w, rt) {
			return
		}
		writeJSON(w, http.StatusOK, rt.CodeTunnel.Start())
	}))

	mux.HandleFunc("POST /capabilities/code-tunnel/stop", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		if !requireTunnelEnabled(w, rt) {
			return
		}
		rt.CodeTunnel.Stop()
		w.WriteHeader(http.StatusNoContent)
	}))

	mux.HandleFunc("GET /sessions", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, rt.Sessions.List())
	}))

	mux.HandleFunc("POST /sessions", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		// Surface-③ start is cwd-less: it defaults to env.cwd (RE-04). The per-session cwd only
		// arrives on the localhost sub-path (the TUI's pwd). The create still emits an open-session
		// signal (the emit lives in Manager.Start, so the Telegram path opens a terminal with no
		// controller change), but the controller does NOT need deliverability: surface ③ writes a
		// PURE contracts.SessionOpResult and never exposes the StartOutcome.Deliverable flag.
		outcome, err := rt.Sessions.Start("", false)
		if err != nil {
			writeInternal(w, "failed to start session")
			return
		}
		writeJSON(w, http.StatusOK, outcome.Result)
	}))

	mux.HandleFunc("DELETE /sessions/{name}", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		// Idempotent: an unknown / already-stopped name still returns 204 (like the tunnel stop).
		if err := rt.Sessions.Stop(r.PathValue("name")); err != nil {
			writeInternal(w, "failed to stop session")
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}))

	mux.HandleFunc("POST /sessions/{name}/clear", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		result, err := rt.Sessions.Clear(r.PathValue("name"))
		if err != nil {
			if session.IsUnknownSession(err) {
				problem.Write(w, problem.New(
					http.StatusNotFound,
					contracts.ProblemTypeNotFound,
					"no session with that name",
				))
				return
			}
			writeInternal(w, "failed to clear session")
			return
		}
		writeJSON(w, http.StatusOK, result)
	}))

	// The SSE notification endpoint (slice 004): a long-lived server→client stream the
	// controller subscribes to, bearer-protected like the rest of ③. It is a route on this
	// control-port mux — not a new port and not the localhost listener.
	mux.HandleFunc("GET /notifications", requireToken(token, notifyHandler(rt)))

	return mux
}

// writeInternal writes a 500 internal problem+json for a non-surviving launch / relaunch.
func writeInternal(w http.ResponseWriter, title string) {
	problem.Write(w, problem.New(
		http.StatusInternalServerError,
		contracts.ProblemTypeInternal,
		title,
	))
}

// requireTunnelEnabled writes a 409 capability-unavailable problem and returns false when
// the tunnel capability is not enabled for this env.
func requireTunnelEnabled(w http.ResponseWriter, rt *runtime.Runtime) bool {
	if rt.CodeTunnel.Enabled() {
		return true
	}
	problem.Write(w, problem.New(
		http.StatusConflict,
		contracts.ProblemTypeCapabilityUnavailable,
		"code-tunnel is not enabled for this environment",
	))
	return false
}

func writeJSON(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}
