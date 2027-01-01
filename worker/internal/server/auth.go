package server

import (
	"crypto/subtle"
	"net/http"
	"strings"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/problem"
)

// bearer extracts the token from an `Authorization: Bearer <token>` header value,
// returning "" for a missing/malformed scheme or an empty token.
func bearer(authorization string) string {
	if authorization == "" {
		return ""
	}
	scheme, token, found := strings.Cut(authorization, " ")
	if !found || !strings.EqualFold(scheme, "bearer") || token == "" {
		return ""
	}
	return token
}

// requireToken wraps next with the per-env control-token check (D004): a constant-time
// compare against the expected token. A missing/malformed/mismatched token — or no token
// configured at all — yields 401 problem+json unauthenticated.
func requireToken(expected string, next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		token := bearer(r.Header.Get("Authorization"))
		if expected == "" || token == "" ||
			subtle.ConstantTimeCompare([]byte(token), []byte(expected)) != 1 {
			problem.Write(w, problem.New(
				http.StatusUnauthorized,
				contracts.ProblemTypeUnauthenticated,
				"Missing or invalid control token",
			))
			return
		}
		next(w, r)
	}
}
