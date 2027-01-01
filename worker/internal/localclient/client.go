// Package localclient is the in-pod HTTP client for the worker's localhost sub-path
// (server.NewLocal on 127.0.0.1:44556). The binary's CLI modes reach the localhost surface through
// it; it is the only caller — there is no worker->controller surface (BND-01/D002). It is
// stdlib-only (net/http + encoding/json) and decodes the generated contract types verbatim.
package localclient

import (
	"bytes"
	"encoding/json"
	"errors"
	"net/http"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// LocalAddr is the fixed localhost address the worker's second listener binds to (adjacent to
// the control port 44555; D063 reasoning). It is per-pod and unreachable on the pod IP.
const LocalAddr = "127.0.0.1:44556"

// BaseURL is the fixed base URL the production binary modes talk to.
const BaseURL = "http://" + LocalAddr

// StartRequest is the internal localhost POST /local/sessions body: the TUI's pwd, the suppress-emit
// control (the --attach path creates WITHOUT emitting an open-session signal, so the extension does
// not ALSO open a transient terminal — no double-open, WK-16), and the id of the VS Code window the
// invocation originated in. It is a worker-local shape (NOT a kubecoder-contracts wire type, D082)
// so carrying the extra fields needs no contract/drift-gate change. An absent/empty cwd means
// "default to env.cwd" (the surface-③ path posts none).
type StartRequest struct {
	Cwd          string `json:"cwd"`                    // absolute pwd; "" => env.cwd default
	SuppressEmit bool   `json:"suppressEmit,omitempty"` // true => create but do NOT emit an open-session signal
	// WindowId is KUBECODER_VSCODE_WINDOW_ID as read by `kc`: the VS Code window whose terminal ran
	// it. Omitted when empty (a plain pod shell, or a window whose extension has not activated), which
	// every subscriber accepts — the pre-window-id behaviour.
	WindowId string `json:"windowId,omitempty"`
	// LaunchId is KUBECODER_VSCODE_LAUNCH_ID as read by `kc`: the ONE extension-launched panel this
	// process runs in. Omitted when empty, which is every invocation the extension did not launch.
	LaunchId string `json:"launchId,omitempty"`
}

// OpenRequest is the internal localhost POST /local/sessions/{name}/open body. The session NAME
// stays in the path; the body carries only the originating VS Code window id and launch id, on
// exactly the terms StartRequest does — the open-existing route emits the SAME open-session signal a
// create does, so leaving it bodiless would fan every reconnect out to every window. Worker-local
// (D082), so it adds no contract change and no Go regeneration.
type OpenRequest struct {
	WindowId string `json:"windowId,omitempty"`
	LaunchId string `json:"launchId,omitempty"`
}

// StartResponse is the worker-local POST /local/sessions response: the wire SessionOpResult fields
// PLUS deliverability (a connected subscriber would have ACCEPTED the emitted signal). It is a
// worker-local shape (not a contract) so adding deliverable needs no contract change; the surface-③
// POST /sessions stays a pure SessionOpResult and never carries it.
type StartResponse struct {
	contracts.SessionOpResult
	Deliverable bool `json:"deliverable"`
}

// OpenResponse is the worker-local POST /local/sessions/{name}/open response: deliverability only
// (the route creates no session, so there is no SessionOpResult to return). It carries NO reason for
// an undeliverable signal — `kc` distinguishes the causes it can from the window id it itself sent.
type OpenResponse struct {
	Deliverable bool `json:"deliverable"`
}

// ErrNotFound is the typed error OpenExisting returns for a 404 (an unknown session name) so the CLI
// can branch on it (vs. a transport/5xx error).
var ErrNotFound = errors.New("session not found")

// ErrRequestFailed is the fall-through every op returns for a status its own switch does not map —
// ErrBusy, ErrNotFound and a create's *RefusalError claim what the code can tell apart, and this one
// is what is left when it can tell nothing further apart. Every print site wraps it behind a lead naming the op, so it
// names no method, path or status code of its own; a `kc` mode has no log to put those in either.
var ErrRequestFailed = errors.New("this environment could not carry out the request; retry it, and if it keeps failing run `kc env restart`")

// Client is the localhost sub-path surface the binary modes depend on. It is an interface so
// the sessioncli decision logic fakes it (no real network in tests).
type Client interface {
	// List returns the unified session list, most-recently-active first (GET /local/sessions).
	List() (contracts.SessionListResponse, error)
	// Cwds returns the launch-cwd candidate list — the /work-relative folders carrying a tracked
	// CLAUDE.md across the configured repos and the other git repos one level under the work root, in
	// discovery order — beside the env's configured launch folder in that same display form
	// (GET /local/sessions/cwds). The in-pod folder picker offers these as launch directories (D104,
	// slice 050).
	Cwds() (contracts.SessionCwdsResponse, error)
	// Start starts a fresh session in cwd (an empty cwd defaults to env.cwd), carrying windowId — the
	// VS Code window this invocation ran in, empty when there is none — and launchId, the
	// extension-launched panel it runs in, empty when there is none. suppressEmit=true creates
	// without emitting an open-session signal (--attach). It returns the wire identity PLUS whether
	// the emitted signal was deliverable — whether a connected subscriber would have ACCEPTED it, so
	// a windowId no live window declared reports false (POST /local/sessions).
	Start(cwd, windowId, launchId string, suppressEmit bool) (result contracts.SessionOpResult, deliverable bool, err error)
	// OpenExisting requests the extension open an EXISTING session by name (signal-only), carrying
	// windowId and launchId on the same terms as Start. It returns whether the signal was deliverable
	// under the same accept rule; an unknown name yields ErrNotFound
	// (POST /local/sessions/{name}/open).
	OpenExisting(name, windowId, launchId string) (deliverable bool, err error)
}

// HTTPClient is the production Client + DriveClient over net/http against a fixed base URL. The
// buffered request/response ops ride `http` (a 10 s total Timeout); the response SSE consumer rides
// the DEDICATED `stream` client (no total Timeout, a context-refreshed idle deadline) so a long turn
// is never aborted at 10 s (M-R3; see stream.go).
type HTTPClient struct {
	baseURL    string
	http       *http.Client
	stream     *http.Client
	streamIdle time.Duration
}

// New builds a production client pointed at the fixed localhost base URL.
func New() *HTTPClient {
	return NewWithBaseURL(BaseURL)
}

// NewWithBaseURL builds a client pointed at an explicit base URL (tests point it at an httptest
// server; production uses BaseURL). The streaming client carries Timeout: 0 (NO total deadline) and
// a dedicated Transport whose ResponseHeaderTimeout bounds only the initial open — the body read is
// governed by the context-refreshed idle deadline in StreamResponse (M-R3).
func NewWithBaseURL(baseURL string) *HTTPClient {
	return &HTTPClient{
		baseURL: baseURL,
		http:    &http.Client{Timeout: 10 * time.Second},
		stream: &http.Client{
			Timeout:   0,
			Transport: &http.Transport{ResponseHeaderTimeout: streamOpenTimeout},
		},
		streamIdle: streamIdleTimeout,
	}
}

// NewShortDeadline builds a client pointed at baseURL whose buffered ops carry `timeout` as their
// TOTAL bound instead of the 10 s default — for a caller that must fail fast rather than wait out a
// sick daemon (the shell-completion reads; statuscli's probeTimeout is the same reasoning applied to
// the health probe). The streaming client is left as NewWithBaseURL built it: a fail-fast caller has
// no response stream to consume.
func NewShortDeadline(baseURL string, timeout time.Duration) *HTTPClient {
	c := NewWithBaseURL(baseURL)
	c.http.Timeout = timeout
	return c
}

// Timeout is the TOTAL bound the buffered ops carry — the 10 s default, or whatever
// NewShortDeadline was handed. It exists for the wiring's own tests: which bound a composed client
// ended up with is otherwise observable only by timing out against a hung daemon, which is a test
// of the constructor rather than of the wiring that chose it.
func (c *HTTPClient) Timeout() time.Duration { return c.http.Timeout }

func (c *HTTPClient) List() (contracts.SessionListResponse, error) {
	var out contracts.SessionListResponse
	resp, err := c.http.Get(c.baseURL + "/local/sessions")
	if err != nil {
		return out, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return out, ErrRequestFailed
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return out, err
	}
	return out, nil
}

// Cwds GETs /local/sessions/cwds and returns the decoded response: the candidate launch directories
// (the discoverer's /work-relative ordered list) and the configured launch folder. It mirrors List():
// GET, status check, decode the contract. An empty/absent cwds key decodes to a nil slice (the
// funnel's empty-candidate case); any failure returns the zero response.
func (c *HTTPClient) Cwds() (contracts.SessionCwdsResponse, error) {
	var out contracts.SessionCwdsResponse
	resp, err := c.http.Get(c.baseURL + "/local/sessions/cwds")
	if err != nil {
		return contracts.SessionCwdsResponse{}, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return contracts.SessionCwdsResponse{}, ErrRequestFailed
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return contracts.SessionCwdsResponse{}, err
	}
	return out, nil
}

func (c *HTTPClient) Start(cwd, windowId, launchId string, suppressEmit bool) (contracts.SessionOpResult, bool, error) {
	var out StartResponse
	body, err := json.Marshal(StartRequest{Cwd: cwd, SuppressEmit: suppressEmit, WindowId: windowId, LaunchId: launchId})
	if err != nil {
		return contracts.SessionOpResult{}, false, err
	}
	resp, err := c.http.Post(c.baseURL+"/local/sessions", "application/json", bytes.NewReader(body))
	if err != nil {
		return contracts.SessionOpResult{}, false, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return contracts.SessionOpResult{}, false, ErrRequestFailed
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return contracts.SessionOpResult{}, false, err
	}
	return out.SessionOpResult, out.Deliverable, nil
}

// OpenExisting POSTs /local/sessions/{name}/open to ask the extension to open an existing session,
// carrying the originating window id and launch id in an OpenRequest body (the name stays in the
// path). A 404 maps to ErrNotFound (so the CLI distinguishes an unknown name from a transport
// failure) — adding a body does not turn a name error into a body error; a 200 decodes the
// deliverability flag.
func (c *HTTPClient) OpenExisting(name, windowId, launchId string) (bool, error) {
	body, err := json.Marshal(OpenRequest{WindowId: windowId, LaunchId: launchId})
	if err != nil {
		return false, err
	}
	resp, err := c.http.Post(c.baseURL+"/local/sessions/"+name+"/open", "application/json", bytes.NewReader(body))
	if err != nil {
		return false, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return false, ErrNotFound
	}
	if resp.StatusCode != http.StatusOK {
		return false, ErrRequestFailed
	}
	var out OpenResponse
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return false, err
	}
	return out.Deliverable, nil
}
