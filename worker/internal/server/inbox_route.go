package server

import (
	"encoding/json"
	"net/http"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/problem"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// deliverInbox writes one message into an interactive session's Claude inbox — surface ③ only; the
// localhost sub-path does not mount it. The body is the inline {"message": "<text>"}, not a shared
// contract model, decoded forgivingly like the rest of ③. Each answer tells the caller what to do
// next: 204 delivered; 503 session-unavailable — the session exists but cannot take a message now,
// try again later; 404 not-found — no session of that name; 409 conflict — a headless session,
// which has no inbox.
func deliverInbox(rt *runtime.Runtime) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var req struct {
			Message string `json:"message"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req) // forgiving: an absent message decodes to ""
		switch err := rt.Drive.DeliverMessage(r.PathValue("name"), req.Message); {
		case err == nil:
			w.WriteHeader(http.StatusNoContent)
		case session.IsSessionUnavailable(err):
			e := problem.New(http.StatusServiceUnavailable, contracts.ProblemTypeSessionUnavailable,
				"session cannot take a message now")
			detail := err.Error()
			e.Detail = &detail
			problem.Write(w, e)
		case session.IsUnknownSession(err):
			writeNotFound(w, "no session with that name")
		case session.IsNotInteractive(err):
			problem.Write(w, problem.New(http.StatusConflict, contracts.ProblemTypeConflict,
				"a headless session has no inbox"))
		default:
			writeInternal(w, "failed to deliver message")
		}
	}
}
