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
	"slices"
	"strings"
	"time"

	"github.com/spf13/cobra"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cexec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/projectcli"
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

// cexecContainerCompletion offers `kc cexec`'s container positional: the controller-projected
// tool-activation map's entries that carry an exec socket, which are the tool sidecars this pod
// actually runs — a name cexec will not run is a name it offers nowhere. The
// list is a HINT, never a contract — a service sidecar has no entry in that map and is therefore not
// offered, yet typing its name in full still reaches exactly the same resolveActivation it always
// did. Nothing about what cexec ACCEPTS is derived from this function.
//
// `cexec` carries DisableFlagParsing, so cobra still calls this at every positional index but hands
// over the argv UNSTRIPPED: the positional count is this function's own to keep. Every dash-leading
// token before the container is one of the grammar's own flags (-t/-T/-s), so the first token
// without a dash IS the container; past it the argv is the remote program and its arguments, which
// nothing in this pod can enumerate.
func cexecContainerCompletion(_ *cobra.Command, args []string, _ string) ([]string, cobra.ShellCompDirective) {
	for _, a := range args {
		if !strings.HasPrefix(a, "-") {
			return nil, cobra.ShellCompDirectiveNoFileComp
		}
	}
	containers, ok := cexec.Containers(cexecDeps())
	if !ok {
		return nil, cobra.ShellCompDirectiveDefault
	}
	return containers, cobra.ShellCompDirectiveNoFileComp
}

// projectComponentCompletion offers `--project`'s component names, read from the same local
// `.kubecoder/project.yaml` the runner itself loads — no network, no daemon. An absent or
// unparseable manifest yields no candidates and no output.
//
// `--project` is a StringSlice, so it accepts the repeatable AND the comma-list form, and cobra
// hands a flag's completion function the WHOLE untokenised current word: `api,` and `api,we` arrive
// verbatim, commas and all. The generated shell script then prefix-matches the returned candidates
// against that same word, so every candidate must repeat the commas already typed — a list of bare
// names matches nothing after `--project api,`.
func projectComponentCompletion(_ *cobra.Command, _ []string, toComplete string) ([]string, cobra.ShellCompDirective) {
	m, found, err := projectcli.Load(projectDeps())
	if !found || err != nil {
		return nil, cobra.ShellCompDirectiveDefault
	}
	prefix, chosen := commaListPrefix(toComplete)
	names := m.Names()
	out := make([]string, 0, len(names))
	for _, name := range names {
		if chosen[name] {
			continue
		}
		out = append(out, prefix+name)
	}
	return out, cobra.ShellCompDirectiveNoFileComp
}

// projectComponentArgCompletion offers the execution verbs' positional component names from the
// same local manifest `--project`'s completion reads, leaving out the names already given as
// positionals. An absent or unparseable manifest yields no candidates and no output.
func projectComponentArgCompletion(_ *cobra.Command, args []string, _ string) ([]string, cobra.ShellCompDirective) {
	m, found, err := projectcli.Load(projectDeps())
	if !found || err != nil {
		return nil, cobra.ShellCompDirectiveDefault
	}
	names := m.Names()
	out := make([]string, 0, len(names))
	for _, name := range names {
		if !slices.Contains(args, name) {
			out = append(out, name)
		}
	}
	return out, cobra.ShellCompDirectiveNoFileComp
}

// staticValueCompletion builds a flag-completion function over a CLOSED value set. It reads nothing —
// no file, no daemon, no network — so it has no failure path and no silent-empty case at all: the
// candidates are compiled in. NoFileComp because a filename is never a valid value for such a flag.
// Its error return at a registration site is discarded: the flag it names is registered on the line
// above, so the lookup cannot fail.
func staticValueCompletion(values ...string) func(*cobra.Command, []string, string) ([]string, cobra.ShellCompDirective) {
	return func(_ *cobra.Command, _ []string, _ string) ([]string, cobra.ShellCompDirective) {
		return values, cobra.ShellCompDirectiveNoFileComp
	}
}

// outputValueCompletion offers `--output`'s accepted values at each of the five commands carrying the
// flag. The candidates are the SAME constants checkOutputValue accepts, so what is offered cannot
// drift from what validates. The third accepted form — the flag absent, which means human — is no
// candidate: there is nothing to type for it.
var outputValueCompletion = staticValueCompletion(outputHuman, outputJSON)

// commaListPrefix splits the comma-list word being completed into the settled part — everything up
// to and including the last comma, which every candidate must repeat — and the set of names already
// named in it, which must not be offered again.
func commaListPrefix(toComplete string) (string, map[string]bool) {
	cut := strings.LastIndex(toComplete, ",")
	if cut < 0 {
		return "", nil
	}
	chosen := make(map[string]bool)
	for _, name := range strings.Split(toComplete[:cut], ",") {
		chosen[name] = true
	}
	return toComplete[:cut+1], chosen
}
