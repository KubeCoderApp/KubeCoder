package server

import (
	"encoding/json"
	"net/http"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/problem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// NewLocal builds the UNAUTHENTICATED localhost sub-path handler (split 2). It is mounted only
// on the dedicated 127.0.0.1:44556 listener; the bind is the security boundary (BND-02) — the
// surface is unreachable on the pod IP, so it carries NO bearer token (the deliberate,
// localhost-scoped D043 exception). The 0.0.0.0 surface-③ mux (server.New) keeps requireToken
// on every protected route and NEVER mounts a /local/* route, so a /local/* request against it
// is 404 (proving the boundary is the bind, not a path check).
//
// It reuses the same rt.Sessions / rt.Drive seams as surface ③ — there is no second registry/tmux
// implementation and no second cross-kind merge — adding only the most-recently-active-first read
// path (Drive.ListLocal).
func NewLocal(rt *runtime.Runtime) http.Handler {
	mux := http.NewServeMux()

	// GET /local/sessions -> the UNIFIED cross-kind list (both the interactive tmux-backed sessions
	// and the headless driven ones, each view carrying its `mode` and its derived `title`) through
	// the SAME Drive coordinator surface ③'s GET /sessions uses — one merge, two front doors. It
	// differs from the ③ list only in order: most-recently-active first (picker order from one
	// call). No headless session and an empty registry -> a bare {}: `omitempty` drops the
	// zero-length list, so the `sessions` key is ABSENT (never `null`, never `[]`) and an in-pod
	// consumer must read absence as the empty list.
	mux.HandleFunc("GET /local/sessions", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, rt.Drive.ListLocal())
	})

	// GET /local/sessions/cwds -> the launch-cwd candidate list (D104) beside the env's configured
	// launch folder, unauthenticated (the bind is the boundary, D071). Mounted ONLY here, so a request
	// against the surface-③ pod-IP mux is 404. Its client is `kc session`'s in-pod picker.
	mux.HandleFunc("GET /local/sessions/cwds", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, rt.Cwds.Cwds())
	})

	// POST /local/sessions -> start a fresh session (lowest-free name) in the request body's cwd
	// (the TUI's pwd) and return its identity PLUS deliverability; a non-surviving launch is 500
	// internal (mirrors surface ③ POST /sessions). The body is decoded forgivingly: an
	// empty/absent/malformed body yields cwd "" (default to env.cwd) and windowId/launchId "" (no
	// originating window ⇒ every subscriber accepts) — the localhost surface is the TUI's own trusted
	// in-pod client, so a malformed body is treated as no cwd, never a 4xx (WK-08/WK-09). The create
	// emits one open-session signal carrying that windowId and launchId (the emit lives in
	// Manager.Start); suppressEmit=true (the --attach path without a launch id) creates WITHOUT
	// emitting so a connected extension does not double-open. The response is the worker-local
	// StartResponse (SessionOpResult + deliverable). It seeds no first instruction: the worker-local
	// body carries no initialPrompt field (that one is surface ③'s), so an in-pod create launches bare.
	mux.HandleFunc("POST /local/sessions", func(w http.ResponseWriter, r *http.Request) {
		var req localclient.StartRequest
		_ = json.NewDecoder(r.Body).Decode(&req) // forgiving: a decode error leaves cwd + both ids ""
		outcome, err := rt.Sessions.Start(req.Cwd, req.WindowId, req.LaunchId, "", req.SuppressEmit)
		if err != nil {
			writeInternal(w, "failed to start session")
			return
		}
		writeJSON(w, http.StatusOK, localclient.StartResponse{
			SessionOpResult: outcome.Result,
			Deliverable:     outcome.Deliverable,
		})
	})

	// POST /local/sessions/started -> the Claude SessionStart hook's started-session report (WK-04).
	// The body is the worker-internal report shape (NOT a kubecoder-contracts wire type, like
	// StartRequest), decoded FORGIVINGLY: an empty/absent/malformed body folds nothing/zero — the
	// localhost surface is the trusted in-pod client, so a bad body is never a 4xx. The daemon folds
	// the report into the registry under the manager mutex (Sessions.ReportStarted). It is mounted
	// ONLY here, so a pod-IP request for this path against the surface-③ mux is 404 (the bind is the
	// boundary). It is a literal segment distinct from GET /local/sessions/{name}; the methods differ.
	mux.HandleFunc("POST "+session.ReportRoutePath, func(w http.ResponseWriter, r *http.Request) {
		var body startedReport
		_ = json.NewDecoder(r.Body).Decode(&body) // forgiving: a decode error folds nothing
		rt.Sessions.ReportStarted(runtime.SessionReport{
			Name:           body.Name,
			SessionId:      body.SessionId,
			Cwd:            body.Cwd,
			LastActivityAt: body.LastActivityAt,
			Source:         body.Source,
		})
		w.WriteHeader(http.StatusNoContent)
	})

	// POST /local/sessions/activity -> the Claude turn-boundary hooks' payload-less poke: a turn of an
	// interactive session has started or resolved, so its derived title and lastActivityAt may have
	// moved. The request carries NO body: the manager folds both onto EVERY interactive registry row
	// whose stored values actually moved, so the derivation outlives the pod that paid for it, while
	// the live GET /status keeps deriving per call. The sole registry writer fires the shared
	// status-changed freshness signal on a successful persist (D126), so this route fires it itself
	// ONLY when the fold wrote nothing — a boundary costs the controller exactly one re-read either
	// way, and this is not a second poke site. Mounted ONLY here, like the started-session report,
	// and 204 for the same reason: the hook has nothing to read back.
	mux.HandleFunc("POST "+session.ActivityRoutePath, func(w http.ResponseWriter, _ *http.Request) {
		if !rt.Sessions.FoldDisplayFields() {
			rt.StatusSignal()
		}
		w.WriteHeader(http.StatusNoContent)
	})

	// POST /local/sessions/{name}/open -> ask the extension to open an EXISTING session by name
	// (signal-only — creates no session, WK-06). The NAME comes from the path; the body is the
	// worker-local OpenRequest carrying only the originating VS Code window id and launch id, decoded
	// as forgivingly as the create route's — an empty/absent/malformed body yields windowId "" (open
	// in every window) and still opens the session, never a 4xx. An unknown name is 404 not-found
	// problem+json (mirrors GET /local/sessions/{name}'s IsUnknownSession mapping) and emits NO
	// signal, with or without a window id — the body can never turn a name error into a body error.
	// A known name emits one open-session signal (name + the registry's recorded cwd + both ids) and
	// returns deliverability. The lookup + emit happen under the manager lock (Sessions.OpenExisting).
	mux.HandleFunc("POST /local/sessions/{name}/open", func(w http.ResponseWriter, r *http.Request) {
		var req localclient.OpenRequest
		_ = json.NewDecoder(r.Body).Decode(&req) // forgiving: a decode error leaves both ids ""
		deliverable, err := rt.Sessions.OpenExisting(r.PathValue("name"), req.WindowId, req.LaunchId)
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
	// extension subscribes to (the open-session push channel, D103). The subscriber DECLARES the
	// window it speaks for via an optional ?windowId= query parameter, which is what makes the
	// emit-time deliverability read routing-aware. It is mounted ONLY here, so a request against the
	// surface-③ pod-IP mux is 404 (the bind is the boundary, WK-01/WK-05).
	mux.HandleFunc("GET /local/sessions/events", openEventsHandler(rt))

	// The headless-drive primitive mirrored for the in-pod kc session CLI (slice 075), unauthenticated
	// like every /local/* route (the bind is the boundary). Headless-only ops carry `headless` in the
	// path; they reach the SAME Drive coordinator as surface ③ via the shared handlers.
	mux.HandleFunc("POST /local/sessions/headless", createHeadless(rt))
	mux.HandleFunc("POST /local/sessions/headless/{name}/messages", sendHeadless(rt))
	mux.HandleFunc("GET /local/sessions/headless/{name}/response", responseSSE(rt))
	mux.HandleFunc("GET /local/sessions/headless/{name}/log", logHeadless(rt))
	mux.HandleFunc("POST /local/sessions/headless/{name}/interrupt", interruptHeadless(rt))

	// GET /local/sessions/{name} -> the UNIFIED status snapshot for either kind (slice 075): a
	// StatusSnapshot (interactive `attached`; headless status/turn/sessionId/agent/model), replacing
	// the old connect-info SessionView (which had no in-repo client consumer — Task 04's `kc session
	// status` is its first). Optional wake-on-idle waitMs (10 s ceiling). An unknown name is 404
	// not-found. The picker's list stays on GET /local/sessions.
	mux.HandleFunc("GET /local/sessions/{name}", statusUnified(rt))

	// DELETE /local/sessions/{name} -> the UNIFIED end (slice 075), kind-aware + idempotent (an
	// unknown name is a 204 no-op), the same Drive coordinator as surface ③.
	mux.HandleFunc("DELETE /local/sessions/{name}", endUnified(rt))

	// POST /local/viewers -> one VS Code window's snapshot of the tmux client PIDs of the session
	// panels it currently has open (slice 108), sent on the extension's heartbeat and on panel
	// open/close. The worker records each PID as claimed now; windows report independently and claims
	// union, so a report only ever speaks for its own panels. The body is decoded as forgivingly as
	// the surface's other writes — a malformed/absent body claims nothing and is never a 4xx (a
	// garbled report can never make the worker refuse), the claims it would have carried simply age
	// out. 204 like the started-session report: the reporter has nothing to read back.
	mux.HandleFunc("POST /local/viewers", func(w http.ResponseWriter, r *http.Request) {
		var body viewerReport
		_ = json.NewDecoder(r.Body).Decode(&body) // forgiving: a decode error claims nothing
		rt.Viewers.Claim(body.Pids)
		w.WriteHeader(http.StatusNoContent)
	})

	return mux
}

// startedReport is the JSON body the Claude SessionStart hook POSTs to POST /local/sessions/started.
// It is a handler-local, worker-internal shape (NOT a kubecoder-contracts wire type) decoded into a
// runtime.SessionReport for the fold. `name` correlates to the registry slot
// ($KUBECODER_SESSION_NAME); `source` decides whether the report folds at all; the rest fold into the
// entry / report holder.
type startedReport struct {
	Name           string `json:"name"`
	SessionId      string `json:"sessionId"`
	Cwd            string `json:"cwd"`
	LastActivityAt string `json:"lastActivityAt"`
	Source         string `json:"source"`
}

// viewerReport is the JSON body a VS Code window POSTs to POST /local/viewers: the tmux client PIDs
// of the session panels open in that window (each panel's Terminal.processId, which IS its tmux
// client's pid — the pid survives `kc`'s exec into tmux) and nothing else. The report carries no
// window identity and no session names: the worker resolves the client and its session from tmux,
// which is authoritative. Handler-local and worker-internal like startedReport — its client is the
// extension, not localclient.
type viewerReport struct {
	Pids []int `json:"pids"`
}
