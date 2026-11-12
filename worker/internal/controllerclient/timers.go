package controllerclient

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"time"
)

// TimerClient is the env-scoped timer family `kc timer` depends on: this env's own project's timers,
// resolved by the controller from the env's record, so no call names a repo. A timer of any other
// project is the controller's 404. *HTTPClient satisfies it.
type TimerClient interface {
	// ListTimers issues GET {baseURL}/environments/{envId}/timers.
	ListTimers(envId string) TimersResponse
	// CreateTimer issues POST {baseURL}/environments/{envId}/timers with req as the body.
	CreateTimer(envId string, req CreateTimerRequest) TimerResponse
	// DeleteTimer issues DELETE {baseURL}/environments/{envId}/timers/{timerId}.
	DeleteTimer(envId, timerId string) LifecycleResponse
}

// CreateTimerRequest is the body of the env-scoped create — the controller's
// CreateEnvironmentTimerRequest, which names no repo. Every value passes through verbatim: the
// controller owns the rules (the one-of at/cron, the RFC 3339 offset, the cron shape, the limits).
// An empty optional is left off the wire.
type CreateTimerRequest struct {
	Title           string `json:"title"`
	Prompt          string `json:"prompt"`
	At              string `json:"at,omitempty"`
	Cron            string `json:"cron,omitempty"`
	Model           string `json:"model,omitempty"`
	ReasoningEffort string `json:"reasoningEffort,omitempty"`
}

// Timer is the tolerant decode of a surface-① Timer: the fields `kc timer`'s human render reads.
// Raw is the document exactly as the controller sent it, which `kc timer list --output=json`
// answers whole.
type Timer struct {
	TimerId     string        `json:"timerId"`
	Title       string        `json:"title"`
	At          *time.Time    `json:"at"`
	Cron        string        `json:"cron"`
	Timezone    string        `json:"timezone"`
	NextRunAt   *time.Time    `json:"nextRunAt"`
	LastSuccess *TimerSuccess `json:"lastSuccess"`
	LastFailure *TimerFailure `json:"lastFailure"`
	// FailedRuns is the number of the retry RetryAt names; a wire null decodes to 0.
	FailedRuns int        `json:"failedRuns"`
	RetryAt    *time.Time `json:"retryAt"`
	InError    bool       `json:"inError"`

	Raw json.RawMessage `json:"-"`
}

// TimerSuccess is the read subset of a timer's last successful run.
type TimerSuccess struct {
	StartedAt time.Time `json:"startedAt"`
}

// TimerFailure is the read subset of a timer's last skipped or failed run.
type TimerFailure struct {
	StartedAt time.Time `json:"startedAt"`
	Outcome   string    `json:"outcome"`
	Reason    string    `json:"reason"`
}

// TimersResponse is ListTimers' classification: the lifecycle verbs' outcomes, plus the timers on a
// LifecycleOK. A 2xx whose body does not decode is LifecycleOther carrying the decode error.
type TimersResponse struct {
	LifecycleResponse
	Timers []Timer
}

// TimerResponse is CreateTimer's classification, carrying the created timer on a LifecycleOK.
type TimerResponse struct {
	LifecycleResponse
	Timer Timer
}

func (c *HTTPClient) ListTimers(envId string) TimersResponse {
	resp, res := c.timerCall(http.MethodGet, c.timersURL(envId), nil)
	if resp == nil {
		return TimersResponse{LifecycleResponse: res}
	}
	defer resp.Body.Close()
	if res.Status != LifecycleOK {
		return TimersResponse{LifecycleResponse: res}
	}

	var page struct {
		Items []json.RawMessage `json:"items"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&page); err != nil {
		return TimersResponse{LifecycleResponse: malformed(resp.StatusCode, "decode timers", err)}
	}
	timers := make([]Timer, 0, len(page.Items))
	for _, raw := range page.Items {
		t, err := decodeTimer(raw)
		if err != nil {
			return TimersResponse{LifecycleResponse: malformed(resp.StatusCode, "decode timers", err)}
		}
		timers = append(timers, t)
	}
	return TimersResponse{LifecycleResponse: res, Timers: timers}
}

func (c *HTTPClient) CreateTimer(envId string, req CreateTimerRequest) TimerResponse {
	body, err := json.Marshal(req)
	if err != nil {
		return TimerResponse{LifecycleResponse: LifecycleResponse{Status: LifecycleTransport, Err: err}}
	}
	resp, res := c.timerCall(http.MethodPost, c.timersURL(envId), body)
	if resp == nil {
		return TimerResponse{LifecycleResponse: res}
	}
	defer resp.Body.Close()
	if res.Status != LifecycleOK {
		return TimerResponse{LifecycleResponse: res}
	}

	var raw json.RawMessage
	if err := json.NewDecoder(resp.Body).Decode(&raw); err != nil {
		return TimerResponse{LifecycleResponse: malformed(resp.StatusCode, "decode timer", err)}
	}
	t, err := decodeTimer(raw)
	if err != nil {
		return TimerResponse{LifecycleResponse: malformed(resp.StatusCode, "decode timer", err)}
	}
	return TimerResponse{LifecycleResponse: res, Timer: t}
}

func (c *HTTPClient) DeleteTimer(envId, timerId string) LifecycleResponse {
	// The id is the caller's positional: escaped, so it can only ever name one path segment.
	resp, res := c.timerCall(http.MethodDelete, c.timersURL(envId)+"/"+url.PathEscape(timerId), nil)
	if resp != nil {
		resp.Body.Close()
	}
	return res
}

func (c *HTTPClient) timersURL(envId string) string {
	return c.baseURL + "/environments/" + envId + "/timers"
}

// timerCall issues one timer request with the self-action bearer and classifies the answer. The
// response is returned open, for the caller to decode and close, on a 2xx only; every other outcome
// is fully classified and the response is nil.
func (c *HTTPClient) timerCall(method, target string, body []byte) (*http.Response, LifecycleResponse) {
	req, err := http.NewRequest(method, target, bytes.NewReader(body))
	if err != nil {
		return nil, LifecycleResponse{Status: LifecycleTransport, Err: err}
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}

	resp, err := c.http.Do(req)
	if err != nil {
		return nil, LifecycleResponse{Status: LifecycleTransport, Err: err}
	}
	if resp.StatusCode/100 == 2 {
		return resp, LifecycleResponse{Status: LifecycleOK}
	}
	defer resp.Body.Close()
	return nil, lifecycleFailure(resp)
}

func decodeTimer(raw json.RawMessage) (Timer, error) {
	var t Timer
	if err := json.Unmarshal(raw, &t); err != nil {
		return Timer{}, err
	}
	t.Raw = raw
	return t, nil
}

// malformed is a 2xx whose body could not be read: the other-status class, explained by the decode
// error rather than by the success code it arrived with.
func malformed(status int, what string, err error) LifecycleResponse {
	return LifecycleResponse{Status: LifecycleOther, HTTPStatus: status, Err: fmt.Errorf("%s: %w", what, err)}
}
