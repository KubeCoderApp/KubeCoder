// Package localclient is the in-pod HTTP client for the worker's localhost sub-path
// (server.NewLocal on 127.0.0.1:44556). The two worker-binary modes (sessioncli) reach the
// localhost surface through it; it is the only caller — there is no worker->controller surface
// (BND-01/D002). It is stdlib-only (net/http + encoding/json) and decodes the generated
// contract types verbatim.
package localclient

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// LocalAddr is the fixed localhost address the worker's second listener binds to (adjacent to
// the control port 44555; D063 reasoning). It is per-pod and unreachable on the pod IP.
const LocalAddr = "127.0.0.1:44556"

// BaseURL is the fixed base URL the production binary modes talk to.
const BaseURL = "http://" + LocalAddr

// StartRequest is the internal localhost POST /local/sessions body: the TUI's pwd. It is a
// worker-local shape (NOT a kubecoder-contracts wire type, D082) so no contract/drift-gate change
// is needed. An absent/empty cwd means "default to env.cwd" (the surface-③ path posts none).
type StartRequest struct {
	Cwd string `json:"cwd"` // absolute pwd; "" => env.cwd default
}

// Client is the localhost sub-path surface the binary modes depend on. It is an interface so
// the sessioncli decision logic fakes it (no real network in tests).
type Client interface {
	// List returns the summary-enriched session list (GET /local/sessions).
	List() (contracts.SessionListResponse, error)
	// Start starts a fresh session in cwd (an empty cwd defaults to env.cwd) and returns its
	// identity (POST /local/sessions).
	Start(cwd string) (contracts.SessionOpResult, error)
}

// HTTPClient is the production Client over net/http against a fixed base URL.
type HTTPClient struct {
	baseURL string
	http    *http.Client
}

// New builds a production client pointed at the fixed localhost base URL.
func New() *HTTPClient {
	return NewWithBaseURL(BaseURL)
}

// NewWithBaseURL builds a client pointed at an explicit base URL (tests point it at an httptest
// server; production uses BaseURL).
func NewWithBaseURL(baseURL string) *HTTPClient {
	return &HTTPClient{
		baseURL: baseURL,
		http:    &http.Client{Timeout: 10 * time.Second},
	}
}

func (c *HTTPClient) List() (contracts.SessionListResponse, error) {
	var out contracts.SessionListResponse
	resp, err := c.http.Get(c.baseURL + "/local/sessions")
	if err != nil {
		return out, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return out, fmt.Errorf("GET /local/sessions: status %d", resp.StatusCode)
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return out, err
	}
	return out, nil
}

func (c *HTTPClient) Start(cwd string) (contracts.SessionOpResult, error) {
	var out contracts.SessionOpResult
	body, err := json.Marshal(StartRequest{Cwd: cwd})
	if err != nil {
		return out, err
	}
	resp, err := c.http.Post(c.baseURL+"/local/sessions", "application/json", bytes.NewReader(body))
	if err != nil {
		return out, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return out, fmt.Errorf("POST /local/sessions: status %d", resp.StatusCode)
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return out, err
	}
	return out, nil
}
