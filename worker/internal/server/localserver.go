package server

import (
	"encoding/json"
	"net/http"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
	"github.com/pvginkel/KubeCoder/worker/internal/problem"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// NewLocal builds the UNAUTHENTICATED localhost sub-path handler (split 2). It is mounted only
// on the dedicated 127.0.0.1:44556 listener; the bind is the security boundary (BND-02) — the
// surface is unreachable on the pod IP, so it carries NO bearer token (the deliberate,
// localhost-scoped D043 exception). The 0.0.0.0 surface-③ mux (server.New) keeps requireToken
// on every protected route and NEVER mounts a /local/* route, so a /local/* request against it
// is 404 (proving the boundary is the bind, not a path check).
//
// It reuses the same rt.Sessions seam as surface ③ — there is no second registry/tmux
// implementation — adding only the summary-enriched read paths (ListLocal/Get).
func NewLocal(rt *runtime.Runtime) http.Handler {
	mux := http.NewServeMux()

	// GET /local/sessions -> the summary-enriched list (each view may carry an optional summary
	// the surface-③ list omits). Empty registry -> { "sessions": [] }.
	mux.HandleFunc("GET /local/sessions", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, rt.Sessions.ListLocal())
	})

	// GET /local/sessions/cwds -> the SAME launch-cwd candidate list as surface-③ GET /sessions/cwds
	// (D104), unauthenticated (the bind is the boundary, D071). Mounted ONLY here, so a request
	// against the surface-③ pod-IP mux is 404. Its in-pod client (the picker) lands in slice 050.
	mux.HandleFunc("GET /local/sessions/cwds", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, rt.Cwds.Cwds())
	})

	// POST /local/sessions -> start a fresh session (lowest-free name) in the request body's cwd
	// (the TUI's pwd) and return its identity PLUS deliverability; a non-surviving launch is 500
	// internal (mirrors surface ③ POST /sessions). The body is decoded forgivingly: an
	// empty/absent/malformed body yields cwd "" (default to env.cwd) — the localhost surface is the
	// TUI's own trusted in-pod client, so a malformed body is treated as no cwd, never a 4xx
	// (WK-08/WK-09). The create emits one open-session signal (the emit lives in Manager.Start);
	// suppressEmit=true (the --attach path) creates WITHOUT emitting so a connected extension does
	// not double-open. The response is the worker-local StartResponse (SessionOpResult + deliverable).
	mux.HandleFunc("POST /local/sessions", func(w http.ResponseWriter, r *http.Request) {
		var req localclient.StartRequest
		_ = json.NewDecoder(r.Body).Decode(&req) // forgiving: a decode error leaves cwd ""
		outcome, err := rt.Sessions.Start(req.Cwd, req.SuppressEmit)
		if err != nil {
			writeInternal(w, "failed to start session")
			return
		}
		writeJSON(w, http.StatusOK, localclient.StartResponse{
			SessionOpResult: outcome.Result,
			Deliverable:     outcome.Deliverable,
		})
	})

	// POST /local/sessions/{name}/open -> ask the extension to open an EXISTING session by name
	// (signal-only — creates no session, WK-06). An unknown name is 404 not-found problem+json
	// (mirrors GET /local/sessions/{name}'s IsUnknownSession mapping) and emits NO signal; a known
	// name emits one open-session signal (name + the registry's recorded cwd) and returns
	// deliverability. The lookup + emit happen under the manager lock (Sessions.OpenExisting).
	mux.HandleFunc("POST /local/sessions/{name}/open", func(w http.ResponseWriter, r *http.Request) {
		deliverable, err := rt.Sessions.OpenExisting(r.PathValue("name"))
		if err != nil {
			if session.IsUnknownSession(err) {
				problem.Write(w, problem.New(
					http.StatusNotFound,
					contracts.ProblemTypeNotFound,
					"no session with that name",
				))
				return
			}
			writeInternal(w, "failed to open session")
			return
		}
		writeJSON(w, http.StatusOK, localclient.OpenResponse{Deliverable: deliverable})
	})

	// GET /local/sessions/events -> the unauthenticated open-session SSE stream the in-pod VS Code
	// extension subscribes to (the open-session push channel, D103). It is mounted ONLY here, so a
	// request against the surface-③ pod-IP mux is 404 (the bind is the boundary, WK-01/WK-05).
	mux.HandleFunc("GET /local/sessions/events", openEventsHandler(rt))

	// GET /local/sessions/{name} -> connect-info for one session (summary-enriched); an unknown
	// name is 404 not-found problem+json (mirrors the surface-③ clear 404 mapping).
	mux.HandleFunc("GET /local/sessions/{name}", func(w http.ResponseWriter, r *http.Request) {
		view, err := rt.Sessions.Get(r.PathValue("name"))
		if err != nil {
			if session.IsUnknownSession(err) {
				problem.Write(w, problem.New(
					http.StatusNotFound,
					contracts.ProblemTypeNotFound,
					"no session with that name",
				))
				return
			}
			writeInternal(w, "failed to get session")
			return
		}
		writeJSON(w, http.StatusOK, view)
	})

	return mux
}
