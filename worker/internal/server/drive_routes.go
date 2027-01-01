package server

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/headless"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/problem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// statusWaitCapMs caps the unified-status wake-on-idle block (Minor 2). GET /sessions/{name}?waitMs
// is a BUFFERED JSON endpoint that rides the controller's shared 15 s worker HTTP client, so a larger
// waitMs is clamped here — safely under 15 s with margin for network + serialisation — so the
// buffered status proxy can never long-poll past the shared client's read timeout into a spurious
// 502. The response SSE (a dedicated streaming client) has NO such cap. Task 05 references this value.
const statusWaitCapMs = 10000

// The headless-drive route handlers below are shared by BOTH front doors: server.New mounts them
// token-wrapped under /sessions/headless/… + the unified /sessions/{name}, server.NewLocal mounts the
// SAME handlers unauthenticated under /local/… (the bind is the boundary). Both reach the one Drive
// coordinator (rt.Drive) — one engine, two front doors, no second implementation. Request bodies are
// decoded forgivingly (the ③ session routes do the same; the localhost surface is a trusted in-pod
// client), and errors map through the raw engine/manager sentinels: headless.IsBusy → 409
// session-busy, headless/session.IsUnknownSession → 404 not-found, the create's sandbox refusals →
// 409 capability-unavailable / 400 validation-error, else 500.

// createHeadless registers a headless session and returns its status snapshot (200). An env NAME
// under session.ReservedEnvPrefix is refused with 400 validation-error before anything is created:
// a pass-through KUBECODER_SESSION_NAME would re-key the session's registry row. A sandboxed create
// on a pod without the profile is 409 capability-unavailable, one whose scope the engine refuses 400
// validation-error, each titled with the engine's cause.
func createHeadless(rt *runtime.Runtime) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var req contracts.HeadlessCreateRequest
		_ = json.NewDecoder(r.Body).Decode(&req) // forgiving: absent/malformed body → all defaults
		for _, kv := range req.Env {
			if name, _, _ := strings.Cut(kv, "="); strings.HasPrefix(name, session.ReservedEnvPrefix) {
				problem.Write(w, problem.New(
					http.StatusBadRequest,
					contracts.ProblemTypeValidationError,
					fmt.Sprintf("invalid env %q: NAME must not begin with %s (reserved for the environment's own variables)",
						kv, session.ReservedEnvPrefix),
				))
				return
			}
		}
		snap, err := rt.Drive.Create(req)
		switch {
		case err == nil:
			writeJSON(w, http.StatusOK, snap)
		case headless.IsSandboxUnavailable(err):
			problem.Write(w, problem.New(http.StatusConflict, contracts.ProblemTypeCapabilityUnavailable, err.Error()))
		case headless.IsInvalidScope(err):
			problem.Write(w, problem.New(http.StatusBadRequest, contracts.ProblemTypeValidationError, err.Error()))
		default:
			writeInternal(w, "failed to create headless session")
		}
	}
}

// sendHeadless delivers one message and returns 202 with NO body; 404 for an unknown/non-headless
// name. A busy session answers a plain send 409 session-busy, and takes an opted-in one (midTurn)
// into its turn in flight until that turn has decided it is over, 409 session-busy after.
func sendHeadless(rt *runtime.Runtime) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var req contracts.HeadlessSendRequest
		_ = json.NewDecoder(r.Body).Decode(&req) // forgiving: an absent message decodes to ""
		switch err := rt.Drive.Send(r.PathValue("name"), req.Message, req.MidTurn); {
		case err == nil:
			w.WriteHeader(http.StatusAccepted)
		case headless.IsBusy(err):
			// A distinct, dedicated problem type (NOT capability-unavailable): it lets the controller ①
			// pass the 409 through so a driver tells "busy, re-poll" from env-not-running / a 500.
			problem.Write(w, problem.New(
				http.StatusConflict,
				contracts.ProblemTypeSessionBusy,
				"session is busy with an in-flight turn",
			))
		case headless.IsUnknownSession(err):
			writeNotFound(w, "no headless session with that name")
		default:
			writeInternal(w, "failed to send message")
		}
	}
}

// logHeadless reads the condensed log head/tail (200 SessionLogResponse; 404 unknown name).
func logHeadless(rt *runtime.Runtime) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		head := clampNonNeg(parseIntDefault(r.URL.Query().Get("head"), 0))
		tail := clampNonNeg(parseIntDefault(r.URL.Query().Get("tail"), 0))
		resp, err := rt.Drive.GetLog(r.PathValue("name"), head, tail)
		if err != nil {
			if headless.IsUnknownSession(err) {
				writeNotFound(w, "no headless session with that name")
				return
			}
			writeInternal(w, "failed to read session log")
			return
		}
		writeJSON(w, http.StatusOK, resp)
	}
}

// interruptHeadless kills the in-flight turn and returns 204 with NO body (404 unknown name).
func interruptHeadless(rt *runtime.Runtime) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if err := rt.Drive.Interrupt(r.PathValue("name")); err != nil {
			if headless.IsUnknownSession(err) {
				writeNotFound(w, "no headless session with that name")
				return
			}
			writeInternal(w, "failed to interrupt session")
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}
}

// statusUnified returns the unified status snapshot for either kind (200 StatusSnapshot; 404 unknown
// name). The optional wake-on-idle waitMs is clamped to statusWaitCapMs.
func statusUnified(rt *runtime.Runtime) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		waitMs := clampWaitMs(parseOptionalInt(r.URL.Query().Get("waitMs")))
		snap, err := rt.Drive.Status(r.Context(), r.PathValue("name"), waitMs)
		if err != nil {
			if headless.IsUnknownSession(err) || session.IsUnknownSession(err) {
				writeNotFound(w, "no session with that name")
				return
			}
			writeInternal(w, "failed to get session status")
			return
		}
		writeJSON(w, http.StatusOK, snap)
	}
}

// endUnified tears a session down kind-aware and returns 204; idempotent (an unknown name is a no-op).
func endUnified(rt *runtime.Runtime) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if err := rt.Drive.End(r.PathValue("name")); err != nil {
			writeInternal(w, "failed to end session")
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}
}

// responseSSE is the response event stream (surface z's SSE response primitive, D150). It is built on
// the EXACT pattern of notifyHandler / openEventsHandler — the http.Flusher check + writeInternal
// fallback, the text/event-stream / no-cache / keep-alive headers + initial flush, a 20 s keepalive
// ticker (sseKeepaliveInterval), ctx.Done() for client disconnect, and the shutdown-drain channel —
// but streams the engine's typed events instead of a hub subscription. `format` picks the file it
// replays: absent, empty or `condensed`, the condensed log as `event: log`(LogEvent) and
// `event: message`(MessageEvent) frames; `raw`, the raw file as `event: raw` frames. Either ends on
// a terminal `event: result`(ResultEvent), or `event: incomplete`(status) at a bounded waitMs.
// Heartbeats replace any fixed poll ceiling — the connection stays open through a quiet turn.
//
// Unlike the buffered JSON endpoints, this NEVER buffers. Any other `format` is a 400
// validation-error, and an unknown/non-headless name errors from the Drive, both BEFORE any header is
// written, so each is a clean problem; only a 200 opens the stream.
func responseSSE(rt *runtime.Runtime) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		flusher, ok := w.(http.Flusher)
		if !ok {
			writeInternal(w, "streaming unsupported")
			return
		}

		open := rt.Drive.StreamResponse
		switch format := r.URL.Query().Get("format"); format {
		case "", "condensed":
		case "raw":
			open = rt.Drive.StreamRawResponse
		default:
			problem.Write(w, problem.New(
				http.StatusBadRequest,
				contracts.ProblemTypeValidationError,
				fmt.Sprintf("invalid format %q: want condensed or raw", format),
			))
			return
		}

		name := r.PathValue("name")
		waitMs := parseOptionalInt(r.URL.Query().Get("waitMs")) // optional; NO cap (dedicated stream)
		offset := clampNonNeg(parseIntDefault(r.URL.Query().Get("offset"), 0))

		ctx := r.Context()
		events, err := open(ctx, name, waitMs, offset)
		if err != nil {
			if headless.IsUnknownSession(err) {
				writeNotFound(w, "no headless session with that name")
				return
			}
			writeInternal(w, "failed to open response stream")
			return
		}

		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-cache")
		w.Header().Set("Connection", "keep-alive")
		w.WriteHeader(http.StatusOK)
		flusher.Flush()

		ticker := time.NewTicker(sseKeepaliveInterval)
		defer ticker.Stop()
		shutdownC := rt.Notifier.ShutdownC()
		for {
			select {
			case <-ctx.Done():
				return // client disconnect
			case <-shutdownC:
				return // worker shutdown broadcast (parity with /notifications)
			case ev, ok := <-events:
				if !ok {
					return // stream ended: terminal result, waitMs bound, or ctx cancel
				}
				if !writeStreamEvent(w, ev) {
					return
				}
				flusher.Flush()
			case <-ticker.C:
				if _, err := fmt.Fprint(w, ": keepalive\n\n"); err != nil {
					return
				}
				flusher.Flush()
			}
		}
	}
}

// writeStreamEvent frames one runtime.StreamEvent as an SSE block: a `raw` frame as
// `event: raw\nid: <offset>\ndata: <line>\n\n`, the line as it is, a tagged one with `tag: <tag>\n`
// between its `id:` and its `data:`; every other kind as `event: <type>\ndata: <json>\n\n`,
// marshaling the Task-01 contract payload exactly as notify.go frames its forward. It returns false
// only on a write error (the client is gone → end the stream); a marshal error skips the one frame
// and keeps the stream (a background-loop swallow, per code-style).
func writeStreamEvent(w http.ResponseWriter, ev runtime.StreamEvent) bool {
	var eventType string
	var payload any
	switch ev.Kind {
	case runtime.StreamEventRaw:
		tag := ""
		if ev.Raw.Tag != "" {
			tag = "tag: " + ev.Raw.Tag + "\n"
		}
		if _, err := fmt.Fprintf(w, "event: raw\nid: %d\n%sdata: %s\n\n", ev.Raw.Offset, tag, ev.Raw.Line); err != nil {
			slog.Error("write response stream event", "error", err)
			return false
		}
		return true
	case runtime.StreamEventLog:
		eventType, payload = "log", ev.Log
	case runtime.StreamEventMessage:
		eventType, payload = "message", ev.Message
	case runtime.StreamEventResult:
		eventType, payload = "result", ev.Result
	case runtime.StreamEventIncomplete:
		eventType, payload = "incomplete", ev.Status
	}
	data, err := json.Marshal(payload)
	if err != nil {
		slog.Error("marshal response stream event", "kind", ev.Kind, "error", err)
		return true
	}
	if _, err := fmt.Fprintf(w, "event: %s\ndata: %s\n\n", eventType, data); err != nil {
		slog.Error("write response stream event", "error", err)
		return false
	}
	return true
}

// writeNotFound writes a 404 not-found problem+json (the shared unknown-session mapping).
func writeNotFound(w http.ResponseWriter, title string) {
	problem.Write(w, problem.New(http.StatusNotFound, contracts.ProblemTypeNotFound, title))
}

// parseIntDefault parses a query int, returning def for an absent/malformed value.
func parseIntDefault(s string, def int) int {
	if s == "" {
		return def
	}
	n, err := strconv.Atoi(s)
	if err != nil {
		return def
	}
	return n
}

// parseOptionalInt parses an optional query int, returning nil for an absent/malformed value.
func parseOptionalInt(s string) *int {
	if s == "" {
		return nil
	}
	n, err := strconv.Atoi(s)
	if err != nil {
		return nil
	}
	return &n
}

// clampNonNeg floors a value at 0 (a negative offset/head/tail is meaningless).
func clampNonNeg(n int) int {
	if n < 0 {
		return 0
	}
	return n
}

// clampWaitMs caps a wake-on-idle waitMs at statusWaitCapMs (nil passes through).
func clampWaitMs(w *int) *int {
	if w != nil && *w > statusWaitCapMs {
		c := statusWaitCapMs
		return &c
	}
	return w
}
