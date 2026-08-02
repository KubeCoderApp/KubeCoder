package main

// Dynamic shell completion for the `kc` tree (slice 091): the candidate functions cobra calls on a
// TAB press. Two rules bind every function here.
//
//   - NOTHING off-pod is ever dialled. The controller client must not appear on a completion path
//     under any deadline; the only network a candidate function may touch is the in-pod daemon's
//     unauthenticated loopback surface.
//   - A failed lookup yields NO candidates and NO output on any stream, and returns the DEFAULT
//     directive so the shell falls back to its own (filename) completion. A failure must never return
//     ShellCompDirectiveNoFileComp, and must never write a diagnostic — the completion stream is the
//     shell's, not an error sink.

import (
	"time"

	"github.com/spf13/cobra"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
)

// completionTimeout bounds the loopback session read a TAB press makes. The daemon is same-pod, so a
// slow answer is itself a failure rather than something to wait out — and the shared client's 10 s
// total would hang the operator's shell mid-completion. statuscli's probeTimeout is the in-tree
// precedent for a per-call bound that declines the client default.
const completionTimeout = 300 * time.Millisecond

// anySessionMode is sessionNameCompletion's unfiltered mode: `kc session status` and `kc session end`
// act on both kinds, so they offer both.
const anySessionMode contracts.SessionMode = ""

// sessionCandidates is the source every session-name completion reads: the daemon's unauthenticated
// loopback session list under completionTimeout — no config load, no self-action token, no
// controller. ok=false means the read failed (unreachable daemon, timeout, non-200, undecodable
// body); the caller then offers nothing and says nothing. It is a var so the per-verb filters are
// testable without a daemon.
var sessionCandidates = func() ([]contracts.SessionView, bool) { return loopbackSessions(localclient.BaseURL) }

// loopbackSessions reads the localhost session list through the shared client under completion's own
// short deadline. Every failure collapses into ok=false: there is nowhere to report an error to on a
// TAB path, and no candidates is exactly the right answer.
func loopbackSessions(baseURL string) ([]contracts.SessionView, bool) {
	resp, err := localclient.NewShortDeadline(baseURL, completionTimeout).List()
	if err != nil {
		return nil, false
	}
	return resp.Sessions, true
}

// sessionNameCompletion builds the ValidArgsFunction for a session-name positional. mode keeps the
// candidates to the kind the verb can actually act on (anySessionMode offers both); `State` is never
// a filter, at any verb. describe renders the label a candidate carries in cobra's
// `name\tdescription` form — nil means every candidate is bare.
//
// Cobra calls a ValidArgsFunction at EVERY positional index and never consults the command's Args
// validator, so an ExactArgs(1) verb suppresses nothing on the TAB path: the index guard below is
// what keeps names to the first positional. The candidates go back unfiltered by the typed word —
// cobra passes what it is given straight through, and the generated shell script is what matches the
// list against the word.
func sessionNameCompletion(mode contracts.SessionMode, describe func(contracts.SessionView) string) func(*cobra.Command, []string, string) ([]string, cobra.ShellCompDirective) {
	return func(_ *cobra.Command, args []string, _ string) ([]string, cobra.ShellCompDirective) {
		if len(args) > 0 {
			return nil, cobra.ShellCompDirectiveNoFileComp
		}
		views, ok := sessionCandidates()
		if !ok {
			return nil, cobra.ShellCompDirectiveDefault
		}
		names := make([]string, 0, len(views))
		for _, v := range views {
			if mode != anySessionMode && v.Mode != mode {
				continue
			}
			names = append(names, sessionCandidate(v, describe))
		}
		return names, cobra.ShellCompDirectiveNoFileComp
	}
}

// sessionCandidate renders one candidate: the bare name, or cobra's `name\tdescription` form when
// describe returns a label for that view.
func sessionCandidate(v contracts.SessionView, describe func(contracts.SessionView) string) string {
	if describe == nil {
		return v.Name
	}
	if desc := describe(v); desc != "" {
		return v.Name + "\t" + desc
	}
	return v.Name
}

// attachPollLabel describes a NON-running `kc session attach` candidate. Such a session is a
// legitimate attach target — the verb's locked 10 s / 0.25 s poll exists precisely to wait for a
// session that is coming back — so it is offered rather than filtered out, and labelled so its poll
// cost is visible at the point the name is chosen. A running candidate carries no description; these
// are the only labels in the tree's completion.
func attachPollLabel(v contracts.SessionView) string {
	if v.State == contracts.SessionStateRunning {
		return ""
	}
	return "stopped - attach waits up to 10s for it to come back"
}
