// Package server builds the worker control API (surface ③) as a net/http mux.
//
// /healthz and /readyz are unauthenticated (k8s probes); /readyz is the load-bearing
// env-ready signal and is 503 until setup completes. /status and the capability endpoints
// require the per-env bearer token. See docs/api/worker-api.md.
package server

import (
	"encoding/json"
	"log/slog"
	"net/http"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/envname"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/problem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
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

	// SetupFinal carries the second half of the snapshot the handler already reads under one lock:
	// the worker's claim that the `setup` block in THIS response is the advisory sequence's last one.
	// The controller cannot derive it from setup.overall, which reads `succeeded` in every gap
	// between one step's outcome and the next step being appended; it is the sole input to the
	// environment's `setupRunning` flag.
	//
	// `sessions` is the whole Claude Code session set, both kinds, from the SAME cross-kind merge
	// GET /sessions serves (rt.Drive.List) and in ③'s order — by name, never the localhost list's
	// recency order — so the controller learns the set from the pull it already makes per northbound
	// poke. Nothing is stored: the set is derived per pull, each half's snapshot read under its own
	// producer's lock like every other caller of that merge, and it is the title / last-activity
	// enrichment that runs off both locks (WK-08). A session-less worker sends no `sessions` key at
	// all (`omitempty`), the same absence-is-the-empty-list rule GET /sessions states.
	//
	// `activity` is the environment's use: the verdict the use monitor last sampled, which pokes only
	// when it flips, and the newest instant of use its sources hold now.
	mux.HandleFunc("GET /status", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		setup, final := rt.SetupSnapshot()
		writeJSON(w, http.StatusOK, contracts.WorkerStatus{
			EnvId:      rt.Config.Env.EnvId,
			Phase:      rt.SetupReport().Phase,
			CodeTunnel: rt.CodeTunnel.Status(),
			Sshd:       rt.Sshd.Status(),
			Editor:     rt.Editor.Status(),
			Https:      rt.Https.Status(),
			Sessions:   rt.Drive.List().Sessions,
			Activity:   rt.EnvUse.Activity(),
			Setup:      setup,
			SetupFinal: final,
		})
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

	// The sshd capability (slice 170). Read-only status plus the controller's host-identity push —
	// there is no start/stop pair, because the capability is deployment-wide and the worker supervises
	// the daemon for the pod's life.
	mux.HandleFunc("GET /capabilities/sshd", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		if !requireSshdEnabled(w, rt) {
			return
		}
		writeJSON(w, http.StatusOK, rt.Sshd.Status())
	}))

	// The worker's only PUT: the controller pushes the env's whole host identity every time — no
	// partial update and no read-back. A body the capability cannot use leaves the previous identity
	// in place and answers 500, so the decode error and the capability's rejection map the same way.
	mux.HandleFunc("PUT /capabilities/sshd/host-identity", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		if !requireSshdEnabled(w, rt) {
			return
		}
		var identity contracts.SshdHostIdentity
		if err := json.NewDecoder(r.Body).Decode(&identity); err != nil {
			writeInternal(w, "failed to decode the host identity")
			return
		}
		if err := rt.Sshd.SetHostIdentity(identity); err != nil {
			slog.Error("host identity push rejected", "error", err)
			writeInternal(w, "failed to apply the host identity")
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}))

	// The controller pushes the certificate for the environment's HTTPS ports and its key, whole every
	// time, on the host identity's terms: no read-back, and a body the capability cannot use leaves
	// the previous certificate in place and answers 500. /status says what is held.
	mux.HandleFunc("PUT /capabilities/https/certificate", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		if !requireHttpsEnabled(w, rt) {
			return
		}
		var push contracts.HttpsCertificate
		if err := json.NewDecoder(r.Body).Decode(&push); err != nil {
			writeInternal(w, "failed to decode the certificate")
			return
		}
		if err := rt.Https.SetCertificate(push); err != nil {
			slog.Error("certificate push rejected", "error", err)
			writeInternal(w, "failed to apply the certificate")
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}))

	// The environment's editor token, which the editor's gate checks: the controller reads it here
	// for the one caller its own route serves. The token rides the body alone and nothing logs it. An
	// editor whose supervisor has not read or made it — none yet, or one that cannot be written —
	// answers 409.
	mux.HandleFunc("GET /capabilities/editor/token", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		editorToken, ok := rt.Editor.Token()
		if !ok {
			problem.Write(w, problem.New(
				http.StatusConflict,
				contracts.ProblemTypeCapabilityUnavailable,
				"the editor has no token",
			))
			return
		}
		writeJSON(w, http.StatusOK, contracts.EditorToken{Token: editorToken})
	}))

	// The UNIFIED cross-kind list (slice 075): both the tmux and the headless sessions, each entry
	// carrying its `mode`. It goes through the Drive coordinator (which merges the two kinds) rather
	// than rt.Sessions.List (interactive-only).
	mux.HandleFunc("GET /sessions", requireToken(token, func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, rt.Drive.List())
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
		//
		// It passes an EMPTY window id and an empty launch id, and the wire SessionStartRequest gains
		// no field for either: the bot has no VS Code window and no panel, and an empty window id is
		// accepted by every subscriber — so a Telegram create keeps opening a panel in every connected
		// window, exactly as before.
		//
		// A present `initialPrompt` is the session's FIRST USER TURN: the worker hands it to the
		// launched Claude at spawn and records it nowhere, so no resume or boot restore replays it.
		// Absent (or empty, or unparseable — the same forgiving terms as cwd) ⇒ no first turn.
		var req contracts.SessionStartRequest
		_ = json.NewDecoder(r.Body).Decode(&req) // forgiving: a decode error leaves cwd + prompt ""
		cwd := ""
		if req.Cwd != nil {
			cwd = *req.Cwd
		}
		initialPrompt := ""
		if req.InitialPrompt != nil {
			initialPrompt = *req.InitialPrompt
		}
		outcome, err := rt.Sessions.Start(cwd, "", "", initialPrompt, false)
		if err != nil {
			writeInternal(w, "failed to start session")
			return
		}
		writeJSON(w, http.StatusOK, outcome.Result)
	}))

	// UNIFIED end (slice 075), kind-aware via the Drive coordinator: a headless name → headless
	// teardown; a tmux name → the tmux stop. Idempotent: an unknown name still returns 204 (a no-op
	// either way, like the tunnel stop).
	mux.HandleFunc("DELETE /sessions/{name}", requireToken(token, endUnified(rt)))

	// UNIFIED status (slice 075): one StatusSnapshot for either kind, dispatched by the Drive
	// coordinator. Optional wake-on-idle waitMs (clamped to the 10 s ceiling). The literal
	// /sessions/headless (and the nested /sessions/headless/{name}/…) take precedence over this
	// {name} pattern (Go 1.22 most-specific-wins); auto-assigned names are claude/claude-N so there
	// is no real collision.
	mux.HandleFunc("GET /sessions/{name}", requireToken(token, statusUnified(rt)))

	// The headless-drive primitive (surface z, slice 075). Headless-only ops carry `headless` in the
	// path; the shared handlers reach the same Drive coordinator the localhost sub-path uses.
	mux.HandleFunc("POST /sessions/headless", requireToken(token, createHeadless(rt)))
	mux.HandleFunc("POST /sessions/headless/{name}/messages", requireToken(token, sendHeadless(rt)))
	mux.HandleFunc("GET /sessions/headless/{name}/response", requireToken(token, responseSSE(rt)))
	mux.HandleFunc("GET /sessions/headless/{name}/log", requireToken(token, logHeadless(rt)))
	mux.HandleFunc("POST /sessions/headless/{name}/interrupt", requireToken(token, interruptHeadless(rt)))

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

	// The env-wide project-command route (slice 076): run a curated `kc project <verb>` across the
	// env's repos, fanned out over the env's repo dirs via rt.Projects; {verb} is validated against
	// setup|build|test|lint (unknown → 404).
	mux.HandleFunc("POST /projects/{verb}", requireToken(token, runProject(rt)))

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

// requireSshdEnabled writes a 409 capability-unavailable problem and returns false when the env's
// input contract carries no sshd block. The check runs before the operation on both routes.
func requireSshdEnabled(w http.ResponseWriter, rt *runtime.Runtime) bool {
	if rt.Sshd.Enabled() {
		return true
	}
	problem.Write(w, problem.New(
		http.StatusConflict,
		contracts.ProblemTypeCapabilityUnavailable,
		"sshd is not enabled for this environment",
	))
	return false
}

// requireHttpsEnabled writes a 409 capability-unavailable problem and returns false when the env has
// no port whose HTTPS the worker ends. The check runs before the operation.
func requireHttpsEnabled(w http.ResponseWriter, rt *runtime.Runtime) bool {
	if rt.Https.Enabled() {
		return true
	}
	problem.Write(w, problem.New(
		http.StatusConflict,
		contracts.ProblemTypeCapabilityUnavailable,
		"the worker ends the HTTPS of no port of this environment",
	))
	return false
}

// writeJSON writes body as the JSON response. A write that fails mid-body leaves no route with
// anything to do about it — the status line is already out — so the encode error is dropped.
func writeJSON(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}
