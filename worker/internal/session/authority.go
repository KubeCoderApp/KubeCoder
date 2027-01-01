package session

import (
	"sort"
	"sync"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// NameAuthority is the single cross-kind session-name allocator (slice 075 review-gate decision).
//
// Names stay in the ONE claude, claude-2, … space across BOTH session kinds (the round-1 disjoint
// headless namespace was dropped). Allocation for either kind — the tmux Manager.Start path and the
// headless engine's create — consults the durable runtime-state.json tmux rows AND the live
// in-memory reservations under this ONE lock, so a headless create and a tmux start can never be
// handed the same name and there is no TOCTOU race between two separate locks. Every {name}-keyed op
// dispatches by checking both sets — a name lives in exactly one kind.
//
// The durable tmux rows are read through the injected tmuxRows func (defaulting to the persisted
// registry); live reservations (both kinds) are tracked here. A tmux reservation may safely be
// released once its row is persisted (the durable read then covers it); a headless reservation is
// held for the session's whole life (Release on end/reap) so it both suppresses collisions and
// answers IsHeadless dispatch.
type NameAuthority struct {
	mu sync.Mutex
	// tmuxRows returns the current durable tmux session names (the persisted runtime-state.json
	// rows). Injected so tests seed a registry (or a scripted set); production reads the registry.
	tmuxRows func() []string
	// reserved maps a live reservation name to the kind that holds it. Headless reservations stay
	// for the session's life; tmux reservations are the in-flight span before the row persists.
	reserved map[string]contracts.SessionMode
}

// NewNameAuthority builds the authority over the durable tmux registry (runtime-state.json). The
// tmux-rows read rides on the same stateDir a test overrides via UseStateDir, so a test seeding a
// registry drives the union with no extra wiring.
func NewNameAuthority() *NameAuthority {
	return NewNameAuthorityWith(registryNames)
}

// NewNameAuthorityWith builds the authority over an explicit durable-name reader. It exists for
// tests that script the tmux side directly (rather than through a seeded registry).
func NewNameAuthorityWith(tmuxRows func() []string) *NameAuthority {
	return &NameAuthority{
		tmuxRows: tmuxRows,
		reserved: map[string]contracts.SessionMode{},
	}
}

// registryNames reads the durable tmux registry and returns its row names.
func registryNames() []string {
	state := ReadRegistry()
	names := make([]string, 0, len(state.Sessions))
	for _, s := range state.Sessions {
		names = append(names, s.Name)
	}
	return names
}

// Allocate reserves and returns the lowest-free name over the UNION of the durable tmux rows and
// every live reservation, recording it under mode. The whole read-compute-reserve runs under the one
// lock so two concurrent Allocate calls (of either kind) never collide. The caller Releases the name
// when the session ends (headless) or after the row persists (tmux).
func (a *NameAuthority) Allocate(mode contracts.SessionMode) string {
	a.mu.Lock()
	defer a.mu.Unlock()

	used := make(map[string]bool)
	for _, n := range a.tmuxRows() {
		used[n] = true
	}
	for n := range a.reserved {
		used[n] = true
	}
	name := LowestFreeNameOver(used)
	a.reserved[name] = mode
	return name
}

// Release drops a live reservation. It is idempotent (releasing an unheld name is a no-op).
func (a *NameAuthority) Release(name string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	delete(a.reserved, name)
}

// IsHeadless reports whether name is a live headless reservation — the dispatch check a {name}-keyed
// op uses to route to the headless engine rather than the tmux Manager.
func (a *NameAuthority) IsHeadless(name string) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.reserved[name] == contracts.SessionModeHeadless
}

// HeadlessNames returns the live headless reservation names, sorted, for the unified-list merge and
// for the tmux side to fold into its own free-name union.
func (a *NameAuthority) HeadlessNames() []string {
	a.mu.Lock()
	defer a.mu.Unlock()
	names := make([]string, 0, len(a.reserved))
	for n, mode := range a.reserved {
		if mode == contracts.SessionModeHeadless {
			names = append(names, n)
		}
	}
	sort.Strings(names)
	return names
}
