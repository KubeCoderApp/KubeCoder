package localclient

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// streamIdleTimeout is the response-SSE idle/per-read deadline. It MUST exceed the worker's 20 s
// keepalive interval (server/notify.go: sseKeepaliveInterval) so a quiet-but-alive stream — one
// carrying only `: keepalive` heartbeats through a long turn — survives indefinitely: every frame,
// including a heartbeat, resets the deadline, and only a genuinely stalled connection (no bytes past
// the deadline) fails. Paired with the dedicated no-total-Timeout client below, this is the M-R3
// invariant: the shared 10 s buffered client (a TOTAL http.Client.Timeout) would abort every real
// turn at 10 s — under the 20 s heartbeat — so the response SSE is NEVER read through it.
const streamIdleTimeout = 30 * time.Second

// streamOpenTimeout bounds waiting for the response headers (the initial 200) so a never-answering
// open cannot hang; the worker flushes the SSE headers immediately, so this only fires on a dead
// connection. It is NOT a total-body deadline — the body read is governed by the context-refreshed
// idle deadline (streamIdleTimeout), which is why the streaming client carries no http.Client.Timeout.
const streamOpenTimeout = 30 * time.Second

// ResponseEventKind discriminates a parsed response-SSE frame.
type ResponseEventKind int

const (
	ResponseEventLog        ResponseEventKind = iota // a condensed log line (Log)
	ResponseEventMessage                             // one assistant message, whole (Message)
	ResponseEventResult                              // the terminal turn result (Result)
	ResponseEventIncomplete                          // a bounded-poll still-working marker (Status)
)

// ResponseEvent is one parsed frame off the response SSE stream: the `event:` field names the kind
// and the `data:` payload is decoded into the matching Task-01 contract model.
type ResponseEvent struct {
	Kind    ResponseEventKind
	Log     contracts.LogEvent
	Message contracts.MessageEvent
	Result  contracts.ResultEvent
	Status  contracts.HeadlessStatus
}

// SetStreamIdleTimeout overrides the response-SSE idle deadline. Production keeps the default
// (streamIdleTimeout); the M-R3 negative test injects a tiny value so a genuinely stalled connection
// fails promptly without a real long sleep. It never shrinks the buffered client's total timeout.
func (c *HTTPClient) SetStreamIdleTimeout(d time.Duration) { c.streamIdle = d }

// StreamResponse opens the response SSE stream at offset and returns a channel of parsed events,
// bounded by waitMs when it is non-nil. It uses the DEDICATED streaming client (c.stream, http.Client.Timeout == 0), NEVER the shared 10 s
// buffered client (M-R3). An unknown/non-headless name is ErrNotFound BEFORE any frame; only a 200
// opens the stream. The channel closes on: the terminal result frame, a read error, a context
// cancel, or an idle timeout (no bytes for streamIdle). The caller distinguishes a clean end (it saw
// a ResponseEventResult) from a drop (channel closed without one) and reconnects with the last offset.
func (c *HTTPClient) StreamResponse(ctx context.Context, name string, waitMs *int, offset int) (<-chan ResponseEvent, error) {
	streamCtx, cancel := context.WithCancel(ctx)
	url := fmt.Sprintf("%s/local/sessions/headless/%s/response?offset=%d", c.baseURL, name, offset)
	if waitMs != nil {
		url += fmt.Sprintf("&waitMs=%d", *waitMs)
	}
	req, err := http.NewRequestWithContext(streamCtx, http.MethodGet, url, nil)
	if err != nil {
		cancel()
		return nil, err
	}
	req.Header.Set("Accept", "text/event-stream")

	resp, err := c.stream.Do(req)
	if err != nil {
		cancel()
		return nil, err
	}
	if resp.StatusCode == http.StatusNotFound {
		resp.Body.Close()
		cancel()
		return nil, ErrNotFound
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		cancel()
		return nil, ErrRequestFailed
	}

	out := make(chan ResponseEvent)
	go pumpResponse(streamCtx, cancel, resp, c.streamIdle, out)
	return out, nil
}

// pumpResponse parses the SSE body frame-by-frame, emitting each typed event on out, and closes out
// when the stream ends. A watchdog goroutine cancels the request context if no bytes arrive within
// idle (which unblocks the blocked body read), so a stalled connection fails instead of hanging; any
// received line — a data frame OR a `: keepalive` comment — resets the watchdog.
func pumpResponse(ctx context.Context, cancel context.CancelFunc, resp *http.Response, idle time.Duration, out chan<- ResponseEvent) {
	defer cancel()
	defer close(out)
	defer resp.Body.Close()

	activity := make(chan struct{}, 1)
	watchdogDone := make(chan struct{})
	defer close(watchdogDone)
	go func() {
		timer := time.NewTimer(idle)
		defer timer.Stop()
		for {
			select {
			case <-activity:
				if !timer.Stop() {
					select {
					case <-timer.C:
					default:
					}
				}
				timer.Reset(idle)
			case <-timer.C:
				cancel() // idle: no bytes for `idle` → abort the blocked read
				return
			case <-watchdogDone:
				return
			}
		}
	}()

	reader := bufio.NewReader(resp.Body)
	var eventType, data string
	for {
		line, err := reader.ReadString('\n')
		if len(line) > 0 {
			select { // any byte resets the idle watchdog
			case activity <- struct{}{}:
			default:
			}
			trimmed := strings.TrimRight(line, "\r\n")
			switch {
			case trimmed == "":
				if ev, ok := parseResponseEvent(eventType, data); ok {
					select {
					case out <- ev:
					case <-ctx.Done():
						return
					}
				}
				eventType, data = "", ""
			case strings.HasPrefix(trimmed, ":"):
				// an SSE comment (`: keepalive`) — activity already reset the watchdog; no event.
			case strings.HasPrefix(trimmed, "event:"):
				eventType = strings.TrimSpace(trimmed[len("event:"):])
			case strings.HasPrefix(trimmed, "data:"):
				data = strings.TrimSpace(trimmed[len("data:"):])
			}
		}
		if err != nil {
			return // EOF, read error, or context cancel (drop / idle) → close the channel
		}
	}
}

// parseResponseEvent decodes one accumulated SSE frame into a ResponseEvent. An unknown type or a
// malformed payload yields ok=false (the frame is skipped, the stream continues).
func parseResponseEvent(eventType, data string) (ResponseEvent, bool) {
	switch eventType {
	case "log":
		var le contracts.LogEvent
		if json.Unmarshal([]byte(data), &le) != nil {
			return ResponseEvent{}, false
		}
		return ResponseEvent{Kind: ResponseEventLog, Log: le}, true
	case "message":
		var me contracts.MessageEvent
		if json.Unmarshal([]byte(data), &me) != nil {
			return ResponseEvent{}, false
		}
		return ResponseEvent{Kind: ResponseEventMessage, Message: me}, true
	case "result":
		var re contracts.ResultEvent
		if json.Unmarshal([]byte(data), &re) != nil {
			return ResponseEvent{}, false
		}
		return ResponseEvent{Kind: ResponseEventResult, Result: re}, true
	case "incomplete":
		var st contracts.HeadlessStatus
		if json.Unmarshal([]byte(data), &st) != nil {
			return ResponseEvent{}, false
		}
		return ResponseEvent{Kind: ResponseEventIncomplete, Status: st}, true
	default:
		return ResponseEvent{}, false
	}
}
