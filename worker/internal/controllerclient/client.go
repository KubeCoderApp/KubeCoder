// Package controllerclient is the worker's first-ever outbound HTTP client to the controller's
// inbound REST API (surface ①). It exists ONLY for the in-pod, operator-invoked `env sync` CLI
// (D101): the long-lived worker server still never originates a controller call (there is no
// worker->controller surface on the serve path; D002). It is deliberately SEPARATE from
// localclient (which is localhost-only and documents itself as the only caller) so the two
// surfaces — and their two distinct bearer tokens — never bleed together.
//
// The client presents the per-env SELF-ACTION token (KUBECODER_ENV_TOKEN) as the bearer; it never
// touches the control token. It is stdlib-only (net/http + encoding/json) and decodes the response
// into a worker-LOCAL SyncResult shape — SyncResult/SyncMode are not in the worker codegen closure,
// so there is no internal/contracts change and the drift gate is unaffected.
package controllerclient

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"time"
)

// SyncStatus is the wire-status classification the caller switches on to map exit codes. It folds
// the controller's responses into the five outcomes `env sync` cares about; the caller never sees a
// raw status code except through OtherStatus.HTTPStatus.
type SyncStatus int

const (
	// StatusOK is a 200: Result carries the decoded SyncResult.
	StatusOK SyncStatus = iota
	// StatusConflict is a 409 (BOTH the env-not-running `conflict` slug and the safe-sync
	// `restart-required` slug — treated identically for the exit code). RestartNeeded carries the
	// deltas the restart-required problem body lists (empty for env-not-running).
	StatusConflict
	// StatusForbidden is a 403 (cross-env / non-whitelisted self-action).
	StatusForbidden
	// StatusOther is any other non-2xx (401/404/422/500): HTTPStatus is preserved for the message.
	StatusOther
	// StatusTransport is "no HTTP response" — the http.Client.Do error. Err carries it.
	StatusTransport
)

// RepoSyncResult mirrors the controller's RepoSyncResult wire shape (worker-local, NOT a contract
// type). The light-touch controller only ever emits outcome "cloned" with reason null, but the
// full shape is decoded verbatim.
type RepoSyncResult struct {
	Path    string  `json:"path"`
	Outcome string  `json:"outcome"`
	Reason  *string `json:"reason"`
}

// SyncResult mirrors the controller's SyncResult wire shape (worker-local, NOT a contract type).
type SyncResult struct {
	Mode             string           `json:"mode"`
	Repos            []RepoSyncResult `json:"repos"`
	RestartNeeded    []string         `json:"restartNeeded"`
	RestartPerformed bool             `json:"restartPerformed"`
}

// SyncResponse is the single typed classification the client returns: the caller switches on Status
// and reads exactly the field that outcome populates.
type SyncResponse struct {
	Status SyncStatus
	// Result is the decoded SyncResult, populated for StatusOK.
	Result SyncResult
	// RestartNeeded is the delta list a 409 restart-required problem body carries (empty for the
	// env-not-running conflict). Populated for StatusConflict.
	RestartNeeded []string
	// HTTPStatus is the raw status code, populated for StatusOther (for the caller's message).
	HTTPStatus int
	// Err is the transport error, populated for StatusTransport.
	Err error
}

// Client is the outbound surface-① client `env sync` depends on. It is an interface so the synccli
// decision logic fakes it (no real network in tests).
type Client interface {
	// Sync issues POST {baseURL}/environments/{envId}/sync with {"mode": mode} and the self-action
	// token as the bearer, returning the typed classification (it never returns an error — a
	// transport failure is folded into SyncResponse{Status: StatusTransport}).
	Sync(envId, mode string) SyncResponse
}

// HTTPClient is the production Client over net/http against the controller's in-cluster base URL.
type HTTPClient struct {
	baseURL string
	token   string
	http    *http.Client
}

// New builds a production client pointed at the controller base URL, presenting the self-action
// token as the bearer. The 10s timeout mirrors localclient.
func New(baseURL, selfActionToken string) *HTTPClient {
	return &HTTPClient{
		baseURL: baseURL,
		token:   selfActionToken,
		http:    &http.Client{Timeout: 10 * time.Second},
	}
}

// syncRequest is the request body shape: the chosen sync mode, always sent explicitly.
type syncRequest struct {
	Mode string `json:"mode"`
}

// problemBody is the tolerant decode target for a 409 problem document — only restartNeeded is
// read (absent => empty, the env-not-running flavour).
type problemBody struct {
	RestartNeeded []string `json:"restartNeeded"`
}

func (c *HTTPClient) Sync(envId, mode string) SyncResponse {
	body, err := json.Marshal(syncRequest{Mode: mode})
	if err != nil {
		// Marshalling a fixed-shape struct cannot fail; treat any failure as transport.
		return SyncResponse{Status: StatusTransport, Err: err}
	}

	url := c.baseURL + "/environments/" + envId + "/sync"
	req, err := http.NewRequest(http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return SyncResponse{Status: StatusTransport, Err: err}
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Content-Type", "application/json")

	resp, err := c.http.Do(req)
	if err != nil {
		return SyncResponse{Status: StatusTransport, Err: err}
	}
	defer resp.Body.Close()

	switch resp.StatusCode {
	case http.StatusOK:
		var out SyncResult
		if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
			// A malformed 200 body is genuinely exceptional — surface it as an other-status so the
			// caller prints a clear message and exits 1 (the status code is the only signal we have).
			return SyncResponse{Status: StatusOther, HTTPStatus: resp.StatusCode, Err: fmt.Errorf("decode sync result: %w", err)}
		}
		return SyncResponse{Status: StatusOK, Result: out}
	case http.StatusConflict:
		var p problemBody
		// Decode tolerantly: the env-not-running conflict body may omit restartNeeded (absent =>
		// empty), and a decode failure simply leaves RestartNeeded nil. Either way the status is
		// Conflict and the exit code is 3.
		_ = json.NewDecoder(resp.Body).Decode(&p)
		return SyncResponse{Status: StatusConflict, RestartNeeded: p.RestartNeeded}
	case http.StatusForbidden:
		return SyncResponse{Status: StatusForbidden}
	default:
		return SyncResponse{Status: StatusOther, HTTPStatus: resp.StatusCode}
	}
}
