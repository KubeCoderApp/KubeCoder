package server

import (
	"encoding/json"
	"errors"
	"net/http"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/projects"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
)

// The env-wide project-command route (slice 076): the surface-③ front door onto the `kc project`
// runner, fanned out over the env's repos by the runtime.Projects seam. POST /projects/{verb} runs a
// curated verb in the env's repos; it is token-protected like the rest of ③ and reaches rt.Projects —
// the handler holds no fan-out logic. Errors map through the seam's sentinels:
// projects.ErrUnknownVerb / ErrUnknownComponent → 404 not-found, any other error (a malformed
// manifest) → 500 internal. A command that RUNS but fails is a normal 200 ProjectCommandResult with
// ok=false, NOT an HTTP error.

// runProject runs `kc project <verb>` across the env's repos and returns the terse result (200
// ProjectCommandResult; 404 unknown verb/component; 500 malformed manifest). The request body is the
// optional ProjectCommandRequest, decoded FORGIVINGLY like the other ③ write routes — an
// absent/malformed/empty body leaves the `project` selector nil (= all components) and never 4xxs.
func runProject(rt *runtime.Runtime) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var req contracts.ProjectCommandRequest
		_ = json.NewDecoder(r.Body).Decode(&req) // forgiving: absent/malformed body → nil selector
		result, err := rt.Projects.Run(r.PathValue("verb"), req.Project)
		if err != nil {
			if errors.Is(err, projects.ErrUnknownVerb) || errors.Is(err, projects.ErrUnknownComponent) {
				writeNotFound(w, err.Error())
				return
			}
			writeInternal(w, "failed to run project command")
			return
		}
		writeJSON(w, http.StatusOK, result)
	}
}
