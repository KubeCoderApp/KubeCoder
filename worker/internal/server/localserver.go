package server

import (
	"net/http"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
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

	// POST /local/sessions -> start a fresh session (lowest-free name) and return its identity;
	// a non-surviving launch is 500 internal (mirrors surface ③ POST /sessions).
	mux.HandleFunc("POST /local/sessions", func(w http.ResponseWriter, _ *http.Request) {
		result, err := rt.Sessions.Start()
		if err != nil {
			writeInternal(w, "failed to start session")
			return
		}
		writeJSON(w, http.StatusOK, result)
	})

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
