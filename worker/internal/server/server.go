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
	"github.com/pvginkel/KubeCoder/worker/internal/envname"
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

	// The launch-cwd candidate list (D104): the folders carrying a tracked CLAUDE.md across the
	// configured repo dirs, rendered /work-relative. The same list the localhost
	// GET /local/sessions/cwds returns; the controller proxies this one on surface ①.
	mux.HandleFunc("GET /sessions/cwds", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, rt.Cwds.Cwds())
	}))

	mux.HandleFunc("POST /sessions", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		// Surface-③ start accepts an OPTIONAL launch cwd (D104 amends D4): the body is the generated
		// SessionStartRequest, decoded FORGIVINGLY — a nil/absent/empty/malformed/extra-field body
		// leaves cwd "" (today's cwd-less default to env.cwd) and never 4xxs; a present `cwd` launches
		// the session in — and records it at (D081) — that directory via the single rule (D091). The
		// create still emits an open-session signal (the emit lives in Manager.Start, so the Telegram
		// path opens a terminal with no controller change), but the controller does NOT need
		// deliverability: surface ③ writes a PURE contracts.SessionOpResult and never exposes the
		// StartOutcome.Deliverable flag.
		var req contracts.SessionStartRequest
		_ = json.NewDecoder(r.Body).Decode(&req) // forgiving: a decode error leaves cwd ""
		cwd := ""
		if req.Cwd != nil {
			cwd = *req.Cwd
		}
		outcome, err := rt.Sessions.Start(cwd, false)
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

	// The live-rename push (slice 052, EP-02): the controller pushes the env's new display name on
	// a rename so the running pod's /run/kubecoder/env-name file (which feeds the in-pod shell
	// prompt) reflects it WITHOUT a restart. The body is the inline {"name": "<trimmed>"} — NOT a
	// shared contract model (kept off the worker Go-codegen closure) — decoded FORGIVINGLY like
	// POST /sessions: a decode error / empty body leaves name "" and clears the file (a deliberate
	// choice — the sole caller is the controller, which always sends a well-formed {"name": str}).
	// A non-empty name rewrites the file; an empty name removes it; respond 204. A local
	// write/remove failure is a 500 problem+json — a worker-internal best-effort code the controller
	// swallows (CT-07), NOT a controller-relied-on contract guarantee. It reads the cfg.EnvNamePath
	// FIELD off rt.Config (the same field the startup establish writes), never a fresh
	// envname.DefaultPath, so the two sites agree byte-for-byte.
	mux.HandleFunc("POST /env-name", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		var req struct {
			Name string `json:"name"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req) // forgiving: a decode error leaves name "" (a clear)
		var err error
		if req.Name != "" {
			err = envname.Write(rt.Config.EnvNamePath, req.Name)
		} else {
			err = envname.Remove(rt.Config.EnvNamePath)
		}
		if err != nil {
			writeInternal(w, "failed to write env-name file")
			return
		}
		w.WriteHeader(http.StatusNoContent)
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
