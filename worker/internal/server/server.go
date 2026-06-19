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

	return mux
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
