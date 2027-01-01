// Package drive is the cross-kind session-drive coordinator (slice 075): one seam over the single
// headless engine (internal/headless) and the tmux session manager (internal/session), reached by
// both worker front doors (the surface-③ mux and the localhost sub-path) so there is no second
// implementation. Headless-only ops forward to the engine; the unified status/end/list ops dispatch
// by which kind owns the name, through the single cross-kind NameAuthority. It satisfies
// runtime.Drive; the HTTP layer frames its results (SSE, problem+json) and never talks to the engine
// or the manager directly.
package drive

import (
	"context"
	"sort"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/headless"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// Interactive is the narrow tmux-manager surface the coordinator dispatches an interactive name to.
// It is satisfied by *session.Manager (production) and the runtime.Sessions fake (tests) — both carry
// List/ListLocal/Stop/Status. Kept narrow (four methods) so the coordinator depends only on what it
// uses.
type Interactive interface {
	// List returns the interactive session views (each carrying mode = interactive).
	List() contracts.SessionListResponse
	// ListLocal returns the same views ordered most-recently-active first — the interactive half of
	// the cross-kind ListLocal merge.
	ListLocal() contracts.SessionListResponse
	// Stop tears down a tmux session; idempotent (an unknown name is a 204 no-op).
	Stop(name string) error
	// Status returns the interactive status snapshot (with `attached`); the unknown-session sentinel
	// (session.IsUnknownSession) for an unknown name.
	Status(name string) (contracts.StatusSnapshot, error)
}

// Coordinator wires the headless engine + the tmux manager behind the single NameAuthority. It is the
// concrete runtime.Drive.
type Coordinator struct {
	interactive Interactive
	engine      *headless.Engine
	authority   *session.NameAuthority
}

// New builds the coordinator over the interactive manager, the headless engine, and the SHARED name
// authority (the same instance the manager's Start path and the engine's Create both allocate
// through, so IsHeadless dispatch is authoritative).
func New(interactive Interactive, engine *headless.Engine, authority *session.NameAuthority) *Coordinator {
	return &Coordinator{interactive: interactive, engine: engine, authority: authority}
}

// Create registers a headless session (headless-only).
func (c *Coordinator) Create(req contracts.HeadlessCreateRequest) (contracts.StatusSnapshot, error) {
	return c.engine.Create(req)
}

// Send delivers one message to a headless session (headless-only); midTurn opts in to a busy
// session taking it into its turn in flight.
func (c *Coordinator) Send(name, message string, midTurn bool) error {
	return c.engine.Send(name, message, midTurn)
}

// GetLog reads a headless session's condensed log head/tail (headless-only).
func (c *Coordinator) GetLog(name string, head, tail int) (contracts.SessionLogResponse, error) {
	return c.engine.GetLog(name, head, tail)
}

// Interrupt kills a headless session's in-flight turn (headless-only).
func (c *Coordinator) Interrupt(name string) error {
	return c.engine.Interrupt(name)
}

// StreamResponse opens the headless response stream and translates the engine's typed events into
// runtime.StreamEvent for the SSE handler (the runtime-level type exists because runtime cannot
// import headless — see runtime.StreamEvent). An unknown/non-headless name errors BEFORE any frame,
// so the server writes a 404 and never opens the stream. The relay goroutine ends when the engine's
// channel closes (terminal result, waitMs bound, or ctx cancel) or ctx is done.
func (c *Coordinator) StreamResponse(ctx context.Context, name string, waitMs *int, offset int) (<-chan runtime.StreamEvent, error) {
	in, err := c.engine.StreamResponse(ctx, name, waitMs, offset)
	if err != nil {
		return nil, err
	}
	return relay(ctx, in), nil
}

// StreamRawResponse is StreamResponse over the engine's raw stream.
func (c *Coordinator) StreamRawResponse(ctx context.Context, name string, waitMs *int, offset int) (<-chan runtime.StreamEvent, error) {
	in, err := c.engine.StreamRawResponse(ctx, name, waitMs, offset)
	if err != nil {
		return nil, err
	}
	return relay(ctx, in), nil
}

// relay translates an engine stream's events until it closes or ctx is done.
func relay(ctx context.Context, in <-chan headless.Event) <-chan runtime.StreamEvent {
	out := make(chan runtime.StreamEvent)
	go func() {
		defer close(out)
		for ev := range in {
			select {
			case out <- translate(ev):
			case <-ctx.Done():
				return
			}
		}
	}()
	return out
}

// translate maps one engine Event to its runtime.StreamEvent framing counterpart.
func translate(ev headless.Event) runtime.StreamEvent {
	switch ev.Kind {
	case headless.EventLog:
		return runtime.StreamEvent{Kind: runtime.StreamEventLog, Log: ev.Log}
	case headless.EventMessage:
		return runtime.StreamEvent{Kind: runtime.StreamEventMessage, Message: ev.Message}
	case headless.EventRaw:
		return runtime.StreamEvent{Kind: runtime.StreamEventRaw, Raw: runtime.RawFrame{Line: ev.Raw.Line, Offset: ev.Raw.Offset, Tag: ev.Raw.Tag}}
	case headless.EventResult:
		return runtime.StreamEvent{Kind: runtime.StreamEventResult, Result: ev.Result}
	default: // headless.EventIncomplete
		return runtime.StreamEvent{Kind: runtime.StreamEventIncomplete, Status: ev.Status}
	}
}

// Status returns the unified snapshot: a headless name → the engine snapshot (with the optional
// wake-on-idle waitMs); any other name → the interactive snapshot (the manager returns the
// unknown-session sentinel for a name it does not track).
func (c *Coordinator) Status(ctx context.Context, name string, waitMs *int) (contracts.StatusSnapshot, error) {
	if c.authority.IsHeadless(name) {
		return c.engine.GetSession(ctx, name, waitMs)
	}
	return c.interactive.Status(name)
}

// End tears down a session kind-aware: a headless name → the engine's teardown; any other name → the
// tmux stop. Both are idempotent, so an unknown name is a 204 no-op either way.
func (c *Coordinator) End(name string) error {
	if c.authority.IsHeadless(name) {
		return c.engine.End(name)
	}
	return c.interactive.Stop(name)
}

// List merges the interactive and headless views into one cross-kind list, each entry carrying its
// mode, sorted by name for a stable order. This is surface ③'s GET /sessions body: with no session
// of either kind the merged slice is zero-length, and `omitempty` drops it, so what goes out is a
// bare {} with no `sessions` key at all (never `null`, never `[]`) — a surface-③ consumer must read
// the absent key as the empty list. { "sessions": [] } appears only on surface ①, where the
// controller re-serializes the proxied read through its own models (D083).
func (c *Coordinator) List() contracts.SessionListResponse {
	views := c.interactive.List().Sessions
	views = append(views, c.engine.ListViews()...)
	sort.Slice(views, func(i, j int) bool { return views[i].Name < views[j].Name })
	return contracts.SessionListResponse{Sessions: views}
}

// ListLocal is the localhost sub-path's cross-kind list: the SAME merge as List over the SAME two
// producers, differing in exactly the one way the localhost list differs from surface ③'s — it
// orders MOST-RECENTLY-ACTIVE FIRST rather than by name, because the picker renders in list order
// from this one call. Every view of either kind carries its derived title (each producer titles
// its own views, off its own lock — nothing derives here); headless views keep the engine's own
// clock as their lastActivityAt — the transcript-derived instant is the interactive kind's answer
// only, and it already happened inside the interactive half.
//
// Both halves are fully computed — each under its OWN lock, released before it returns (the manager
// mutex in ListLocal, the engine lock in ListViews) — and the merge + sort run over the two results
// outside both, so this path never holds one lock while taking the other and never sorts under
// either. The merged slice is built with make+append, so an empty registry AND no headless sessions
// still yield a non-nil zero-length slice — but `omitempty` drops a zero-length slice whether or not
// it is nil, so what goes out is a bare {} with no `sessions` key at all (never `null`). Absence is
// the empty list on both worker surfaces; { "sessions": [] } appears only on surface ①, where the
// controller re-serializes the proxied read through its own models (D083).
func (c *Coordinator) ListLocal() contracts.SessionListResponse {
	interactiveViews := c.interactive.ListLocal().Sessions
	headlessViews := c.engine.ListViews()
	views := make([]contracts.SessionView, 0, len(interactiveViews)+len(headlessViews))
	views = append(views, interactiveViews...)
	views = append(views, headlessViews...)
	sort.SliceStable(views, func(i, j int) bool {
		return views[i].LastActivityAt.After(views[j].LastActivityAt)
	})
	return contracts.SessionListResponse{Sessions: views}
}
