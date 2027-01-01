package session

import (
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// TestNameAuthorityAllocatesOverTmuxRows proves headless allocation skips the durable tmux rows.
func TestNameAuthorityAllocatesOverTmuxRows(t *testing.T) {
	a := NewNameAuthorityWith(func() []string { return []string{"claude"} })
	if got := a.Allocate(contracts.SessionModeHeadless); got != "claude-2" {
		t.Fatalf("Allocate over {claude} = %q, want claude-2", got)
	}
}

// TestNameAuthorityInterleavedNoCollision stands up BOTH kinds through the one authority and
// asserts non-colliding unified names + correct dispatch (CT-28). A tmux "start" reserves through
// the same authority (as Task 03 wires Manager.Start); a headless create reserves too; interleaved,
// they never share a name.
func TestNameAuthorityInterleavedNoCollision(t *testing.T) {
	a := NewNameAuthorityWith(func() []string { return nil })

	n1 := a.Allocate(contracts.SessionModeInteractive) // tmux start
	n2 := a.Allocate(contracts.SessionModeHeadless)    // headless create
	n3 := a.Allocate(contracts.SessionModeInteractive) // tmux start
	n4 := a.Allocate(contracts.SessionModeHeadless)    // headless create

	seen := map[string]bool{}
	for _, n := range []string{n1, n2, n3, n4} {
		if seen[n] {
			t.Fatalf("collision: %q allocated twice across kinds (got %q,%q,%q,%q)", n, n1, n2, n3, n4)
		}
		seen[n] = true
	}
	if n1 != "claude" || n2 != "claude-2" || n3 != "claude-3" || n4 != "claude-4" {
		t.Fatalf("unexpected names: %q,%q,%q,%q", n1, n2, n3, n4)
	}

	// Dispatch: a name lives in exactly one kind.
	if !a.IsHeadless(n2) || !a.IsHeadless(n4) {
		t.Errorf("IsHeadless(headless names) = false, want true (%q,%q)", n2, n4)
	}
	if a.IsHeadless(n1) || a.IsHeadless(n3) {
		t.Errorf("IsHeadless(tmux names) = true, want false (%q,%q)", n1, n3)
	}
}

// TestNameAuthorityReleaseFreesName proves a released reservation is reused and drops dispatch.
func TestNameAuthorityReleaseFreesName(t *testing.T) {
	a := NewNameAuthorityWith(func() []string { return nil })

	first := a.Allocate(contracts.SessionModeHeadless) // claude
	second := a.Allocate(contracts.SessionModeHeadless)
	if first != "claude" || second != "claude-2" {
		t.Fatalf("got %q,%q want claude,claude-2", first, second)
	}
	a.Release(first)
	if a.IsHeadless(first) {
		t.Errorf("IsHeadless(%q) after Release = true, want false", first)
	}
	if got := a.Allocate(contracts.SessionModeHeadless); got != "claude" {
		t.Errorf("Allocate after Release = %q, want claude (reused)", got)
	}
}

// TestNameAuthorityHeadlessNames returns only the live headless reservations, sorted.
func TestNameAuthorityHeadlessNames(t *testing.T) {
	a := NewNameAuthorityWith(func() []string { return nil })
	a.Allocate(contracts.SessionModeInteractive) // claude (tmux)
	h1 := a.Allocate(contracts.SessionModeHeadless)
	h2 := a.Allocate(contracts.SessionModeHeadless)

	got := a.HeadlessNames()
	if len(got) != 2 || got[0] != h1 || got[1] != h2 {
		t.Fatalf("HeadlessNames = %v, want [%q %q]", got, h1, h2)
	}
}

// TestNameAuthorityFromSeededRegistry proves the production reader (registryNames) drives the union
// off the durable registry.
func TestNameAuthorityFromSeededRegistry(t *testing.T) {
	prev := SetStateDir(t.TempDir())
	t.Cleanup(func() { SetStateDir(prev) })
	if err := WriteRegistry(contracts.RuntimeState{
		Sessions: []contracts.SessionEntry{{Name: "claude"}, {Name: "claude-2"}},
	}); err != nil {
		t.Fatalf("WriteRegistry: %v", err)
	}
	a := NewNameAuthority()
	if got := a.Allocate(contracts.SessionModeHeadless); got != "claude-3" {
		t.Fatalf("Allocate over seeded {claude,claude-2} = %q, want claude-3", got)
	}
}
