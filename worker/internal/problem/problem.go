// Package problem renders RFC 9457 application/problem+json errors for the worker
// control API (surface ③). Every non-2xx response is a Problem document with a stable
// `type` slug, matching the other KubeCoder surfaces. The worker only ever raises
// unauthenticated (401), capability-unavailable (409) and internal (500).
package problem

import (
	"encoding/json"
	"net/http"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// ContentType is the RFC 9457 media type for problem responses.
const ContentType = "application/problem+json"

// Error carries the HTTP status, the problem type slug, a title, and an optional detail.
type Error struct {
	Status int
	Type   contracts.ProblemType
	Title  string
	Detail *string
}

// Error implements the error interface so a ProblemError can be returned/raised.
func (e *Error) Error() string {
	return e.Title
}

// New builds a problem Error with the given status, type slug and title.
func New(status int, typ contracts.ProblemType, title string) *Error {
	return &Error{Status: status, Type: typ, Title: title}
}

// Write serialises a Problem document for the given Error and writes it to w with the
// problem+json content-type and the carried status code. A nil Detail is omitted.
func Write(w http.ResponseWriter, e *Error) {
	doc := contracts.Problem{
		Type:   string(e.Type),
		Title:  e.Title,
		Status: e.Status,
		Detail: e.Detail,
	}
	w.Header().Set("Content-Type", ContentType)
	w.WriteHeader(e.Status)
	_ = json.NewEncoder(w).Encode(doc)
}
