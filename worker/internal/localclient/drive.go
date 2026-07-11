package localclient

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// ErrBusy is the typed error the drive methods return for a 409 session-busy (a send to a session
// with an in-flight turn). The CLI branches on it (a distinct nonzero exit + honest line) so a
// "busy, retry" is never collapsed into a generic failure. ErrNotFound (client.go) covers the 404.
var ErrBusy = fmt.Errorf("session busy")

// DriveClient is the localhost headless-drive surface the `kc session` create-headless/send/
// interrupt/status/end subcommands depend on (slice 075). It is an interface so the sessioncli
// decision logic fakes it (no real network in tests). The production *HTTPClient satisfies BOTH this
// and the connect-side Client. The buffered ops ride the shared 10 s client; StreamResponse uses the
// DEDICATED no-total-timeout streaming client (see stream.go) — the shared client's total Timeout
// would abort every real turn (M-R3).
type DriveClient interface {
	// CreateHeadless registers a headless session and returns its create-time status snapshot
	// (POST /local/sessions/headless).
	CreateHeadless(req contracts.HeadlessCreateRequest) (contracts.StatusSnapshot, error)
	// SendHeadless delivers one message to a headless session (POST .../messages). A 202 is nil; a
	// 409 is ErrBusy (an in-flight turn); a 404 is ErrNotFound (unknown / non-headless name).
	SendHeadless(name, message string) error
	// InterruptHeadless resolves a headless session's in-flight turn as interrupted (POST
	// .../interrupt). A 204 is nil; a 404 is ErrNotFound.
	InterruptHeadless(name string) error
	// StatusSession returns the unified status snapshot for either kind (GET /local/sessions/{name}).
	// A 404 is ErrNotFound.
	StatusSession(name string) (contracts.StatusSnapshot, error)
	// EndSession tears a session down kind-aware (DELETE /local/sessions/{name}); idempotent, so an
	// unknown name is a 204 no-op → nil.
	EndSession(name string) error
	// StreamResponse opens the response SSE stream at offset (GET .../response?offset=M) and returns
	// a channel of parsed events. An unknown/non-headless name errors (ErrNotFound) BEFORE any frame;
	// a mid-stream drop / idle timeout closes the channel WITHOUT a terminal result event, so the
	// caller reconnects with the last-seen offset. Implemented in stream.go on the dedicated client.
	StreamResponse(ctx context.Context, name string, offset int) (<-chan ResponseEvent, error)
}

// CreateHeadless POSTs /local/sessions/headless with the create request and decodes the create-time
// StatusSnapshot (name assigned, status starting→idle, sessionId empty).
func (c *HTTPClient) CreateHeadless(req contracts.HeadlessCreateRequest) (contracts.StatusSnapshot, error) {
	var out contracts.StatusSnapshot
	body, err := json.Marshal(req)
	if err != nil {
		return out, err
	}
	resp, err := c.http.Post(c.baseURL+"/local/sessions/headless", "application/json", bytes.NewReader(body))
	if err != nil {
		return out, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return out, fmt.Errorf("POST /local/sessions/headless: status %d", resp.StatusCode)
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return out, err
	}
	return out, nil
}

// SendHeadless POSTs one message to a headless session, mapping the status codes: 202 → nil (the
// turn started), 409 → ErrBusy, 404 → ErrNotFound, anything else → a transport-shaped error.
func (c *HTTPClient) SendHeadless(name, message string) error {
	body, err := json.Marshal(contracts.HeadlessSendRequest{Message: message})
	if err != nil {
		return err
	}
	resp, err := c.http.Post(c.baseURL+"/local/sessions/headless/"+name+"/messages", "application/json", bytes.NewReader(body))
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	switch resp.StatusCode {
	case http.StatusAccepted:
		return nil
	case http.StatusConflict:
		return ErrBusy
	case http.StatusNotFound:
		return ErrNotFound
	default:
		return fmt.Errorf("POST /local/sessions/headless/%s/messages: status %d", name, resp.StatusCode)
	}
}

// InterruptHeadless POSTs .../interrupt: 204 → nil, 404 → ErrNotFound, else a transport error.
func (c *HTTPClient) InterruptHeadless(name string) error {
	resp, err := c.http.Post(c.baseURL+"/local/sessions/headless/"+name+"/interrupt", "application/json", nil)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	switch resp.StatusCode {
	case http.StatusNoContent:
		return nil
	case http.StatusNotFound:
		return ErrNotFound
	default:
		return fmt.Errorf("POST /local/sessions/headless/%s/interrupt: status %d", name, resp.StatusCode)
	}
}

// StatusSession GETs /local/sessions/{name} and decodes the unified StatusSnapshot; a 404 maps to
// ErrNotFound so the CLI distinguishes an unknown name from a transport failure.
func (c *HTTPClient) StatusSession(name string) (contracts.StatusSnapshot, error) {
	var out contracts.StatusSnapshot
	resp, err := c.http.Get(c.baseURL + "/local/sessions/" + name)
	if err != nil {
		return out, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return out, ErrNotFound
	}
	if resp.StatusCode != http.StatusOK {
		return out, fmt.Errorf("GET /local/sessions/%s: status %d", name, resp.StatusCode)
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return out, err
	}
	return out, nil
}

// EndSession DELETEs /local/sessions/{name}. The route is idempotent (an unknown name is a 204
// no-op), so only a non-204 is an error.
func (c *HTTPClient) EndSession(name string) error {
	req, err := http.NewRequest(http.MethodDelete, c.baseURL+"/local/sessions/"+name, nil)
	if err != nil {
		return err
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusNoContent {
		return fmt.Errorf("DELETE /local/sessions/%s: status %d", name, resp.StatusCode)
	}
	return nil
}
