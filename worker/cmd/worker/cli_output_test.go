package main

import (
	"sort"
	"strings"
	"testing"

	"github.com/spf13/cobra"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/catalogcli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/envdescribecli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/projectcli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sessioncli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/timercli"
)

// --- slice 098 R3: an unrecognised --output value is a usage rejection at EVERY carrier ---
//
// The sameness is the point of the change, so the carriers are one table driven by three tests: the
// accepted set (`human`, `json`, the flag absent, an explicit `--output=""`), the rejection of
// everything else, and a sweep proving the table IS the tree's carrier set — a sixth carrier cannot
// join the tree without joining these tests.

// outputSeamCall records whether a carrier's action seam ran, and with which jsonOutput.
type outputSeamCall struct {
	calls int
	json  bool
}

// outputCarrier is one `--output`-carrying command: its command path, the argv that resolves it
// (positionals included, flag excluded), and the installer that swaps its action seam for a recorder.
type outputCarrier struct {
	path string
	argv []string
	stub func(t *testing.T) *outputSeamCall
}

func outputCarriers() []outputCarrier {
	return []outputCarrier{
		{"session list", []string{"session", "list"}, func(t *testing.T) *outputSeamCall {
			rec := &outputSeamCall{}
			orig := listSessions
			t.Cleanup(func() { listSessions = orig })
			listSessions = func(_ sessioncli.ListDeps, jsonOutput bool) int {
				rec.calls++
				rec.json = jsonOutput
				return 0
			}
			return rec
		}},
		{"session status", []string{"session", "status", "claude"}, func(t *testing.T) *outputSeamCall {
			rec := &outputSeamCall{}
			orig := statusSession
			t.Cleanup(func() { statusSession = orig })
			statusSession = func(_ sessioncli.DriveDeps, _ string, jsonOutput bool) int {
				rec.calls++
				rec.json = jsonOutput
				return 0
			}
			return rec
		}},
		{"env describe", []string{"env", "describe"}, func(t *testing.T) *outputSeamCall {
			rec := &outputSeamCall{}
			orig := envDescribe
			t.Cleanup(func() { envDescribe = orig })
			envDescribe = func(_ envdescribecli.Deps, jsonOutput bool) int {
				rec.calls++
				rec.json = jsonOutput
				return 0
			}
			return rec
		}},
		{"catalog", []string{"catalog"}, func(t *testing.T) *outputSeamCall {
			rec := &outputSeamCall{}
			orig := catalogRun
			t.Cleanup(func() { catalogRun = orig })
			catalogRun = func(_ catalogcli.Deps, jsonOutput bool) int {
				rec.calls++
				rec.json = jsonOutput
				return 0
			}
			return rec
		}},
		{"timer list", []string{"timer", "list"}, func(t *testing.T) *outputSeamCall {
			rec := &outputSeamCall{}
			orig := timerList
			t.Cleanup(func() { timerList = orig })
			timerList = func(_ timercli.Deps, jsonOutput bool) int {
				rec.calls++
				rec.json = jsonOutput
				return 0
			}
			return rec
		}},
		{"project list", []string{"project", "list"}, func(t *testing.T) *outputSeamCall {
			rec := &outputSeamCall{}
			orig := projectList
			t.Cleanup(func() { projectList = orig })
			projectList = func(_ projectcli.Deps, jsonOutput bool) int {
				rec.calls++
				rec.json = jsonOutput
				return 0
			}
			return rec
		}},
	}
}

// TestUnrecognisedOutputValueRejected: `--output=yaml` — the card's reproduction — exits 2 at every
// carrier with the COMMAND's own one-line message naming the accepted values, and the action seam
// never runs, so the rejection lands before any controller / daemon / manifest work: no cobra
// `Error:` line and no usage block, because the RunE exits through the seam and returns nil.
func TestUnrecognisedOutputValueRejected(t *testing.T) {
	forms := []struct {
		name string
		flag []string
	}{
		{"joined", []string{"--output=yaml"}},
		{"separated", []string{"--output", "yaml"}},
	}
	for _, c := range outputCarriers() {
		for _, f := range forms {
			t.Run(c.path+" "+f.name, func(t *testing.T) {
				rec := c.stub(t)

				argv := append(append([]string{}, c.argv...), f.flag...)
				code, stdout, stderr := runCLI(t, argv)

				if code != 2 {
					t.Fatalf("%v exit = %d, want 2 (usage error)", argv, code)
				}
				if rec.calls != 0 {
					t.Errorf("%v ran its action seam %d times — the value must be rejected before any work", argv, rec.calls)
				}
				for _, want := range []string{"invalid --output", `"yaml"`, "human", "json"} {
					if !strings.Contains(stderr, want) {
						t.Errorf("%v: rejection message missing %q; got:\n%s", argv, want, stderr)
					}
				}
				if strings.Contains(stdout, "Usage:") {
					t.Errorf("%v gained a usage block — the command reports itself and returns nil; got:\n%s", argv, stdout)
				}
				if strings.Contains(stderr, "Error:") {
					t.Errorf("%v gained a cobra error line — the command reports itself; got:\n%s", argv, stderr)
				}
			})
		}
	}
}

// TestAcceptedOutputValues: the accepted set is identical at every carrier — `json` (jsonOutput
// true), `human`, the flag absent, and an explicitly empty `--output=` (all three human). Each runs
// its seam exactly once, exits 0, and prints nothing of cobra's own.
func TestAcceptedOutputValues(t *testing.T) {
	values := []struct {
		name string
		flag []string
		json bool
	}{
		{"flag absent", nil, false},
		{"json", []string{"--output=json"}, true},
		{"human", []string{"--output=human"}, false},
		{"explicitly empty", []string{"--output="}, false},
	}
	for _, c := range outputCarriers() {
		for _, v := range values {
			t.Run(c.path+" "+v.name, func(t *testing.T) {
				rec := c.stub(t)

				argv := append(append([]string{}, c.argv...), v.flag...)
				code, stdout, stderr := runCLI(t, argv)

				if code != 0 {
					t.Fatalf("%v exit = %d, want 0 (the seam's code)", argv, code)
				}
				if rec.calls != 1 {
					t.Fatalf("%v ran its action seam %d times, want 1", argv, rec.calls)
				}
				if rec.json != v.json {
					t.Errorf("%v → jsonOutput = %v, want %v", argv, rec.json, v.json)
				}
				if stdout != "" || stderr != "" {
					t.Errorf("%v printed on an accepted value (out=%q err=%q)", argv, stdout, stderr)
				}
			})
		}
	}
}

// carriesOutput reports whether cmd can be handed an `--output` VALUE to act on — the guard's
// definition of a carrier. Two halves, both load-bearing:
//
//   - The EFFECTIVE flag set, not cmd.Flags(). On a never-executed tree cmd.Flags() holds only the
//     locally declared, non-persistent flags; cobra folds the persistent sets in from
//     mergePersistentFlags (cobra@v1.9.1 command.go:1893), which a dozen paths call — ParseFlags,
//     LocalFlags, InheritedFlags and the help/usage renderers among them — but building a tree and
//     walking it reaches none of them. LocalFlags() covers a local or own-PersistentFlags()
//     registration and InheritedFlags() a parent's — and calling either forces that merge, so a walk
//     over a freshly built tree sees the flag however it was registered.
//   - Runnable only. A non-runnable command is a pure container: it can inherit a persistent
//     `--output` but has no RunE to thread a value through, so it is not a carrier and owes the table
//     nothing — its runnable children are the carriers. A runnable command IS one even when its RunE
//     only renders help, because it still accepts the value.
func carriesOutput(cmd *cobra.Command) bool {
	if !cmd.Runnable() {
		return false
	}
	return cmd.LocalFlags().Lookup("output") != nil || cmd.InheritedFlags().Lookup("output") != nil
}

// outputCarrierPaths sweeps a command tree and returns every carrier's full command path.
func outputCarrierPaths(root *cobra.Command) map[string]bool {
	found := map[string]bool{}
	var walk func(cmd *cobra.Command)
	walk = func(cmd *cobra.Command) {
		if carriesOutput(cmd) {
			found[cmd.CommandPath()] = true
		}
		for _, sub := range cmd.Commands() {
			walk(sub)
		}
	}
	walk(root)
	return found
}

// TestEveryOutputCarrierIsTabled: the table above IS the tree's set of `--output` carriers. Walking
// the built tree is what makes R3 a convention rather than five edits — a new carrier that skips
// checkOutputValue cannot pass unnoticed, because it must first appear here.
func TestEveryOutputCarrierIsTabled(t *testing.T) {
	tabled := map[string]bool{}
	for _, c := range outputCarriers() {
		tabled["kc "+c.path] = true
	}

	registered := outputCarrierPaths(newRootCmd())

	for path := range registered {
		if !tabled[path] {
			t.Errorf("`%s` carries --output but is not in outputCarriers() — every carrier shares one accepted value set", path)
		}
	}
	for path := range tabled {
		if !registered[path] {
			t.Errorf("outputCarriers() lists `%s`, which no longer carries --output", path)
		}
	}
}

// TestOutputCarrierSweepSeesEveryRegistration pins the reach of the sweep above against synthetic
// trees, because the guard is only as good as its detection: every shipped carrier registers
// `--output` locally, so the tree itself cannot show whether a persistently-registered one would be
// seen. It would not have been before this test — cmd.Flags() is not the effective set on an
// unexecuted tree — and such a carrier would have rendered human columns for `--output=yaml` with the
// guard green.
func TestOutputCarrierSweepSeesEveryRegistration(t *testing.T) {
	runnable := func(*cobra.Command, []string) error { return nil }

	// One root persistent registration, inherited by the whole tree.
	inherited := &cobra.Command{Use: "inherited"}
	inherited.PersistentFlags().String("output", "", "inherited by every command below")
	container := &cobra.Command{Use: "container"} // no RunE: inherits the flag, cannot act on a value
	container.AddCommand(&cobra.Command{Use: "leaf", RunE: runnable})
	inherited.AddCommand(&cobra.Command{Use: "verb", RunE: runnable}, container)

	// The two per-command registration forms, with no inherited flag in play.
	declared := &cobra.Command{Use: "declared"}
	local := &cobra.Command{Use: "local", RunE: runnable}
	local.Flags().String("output", "", "declared locally")
	own := &cobra.Command{Use: "own-persistent", RunE: runnable}
	own.PersistentFlags().String("output", "", "declared on its own persistent set")
	declared.AddCommand(local, own, &cobra.Command{Use: "unrelated", RunE: runnable})

	for _, tc := range []struct {
		name string
		root *cobra.Command
		want []string
	}{
		{"a parent's persistent set", inherited, []string{"inherited verb", "inherited container leaf"}},
		{"a command's own local or persistent set", declared, []string{"declared local", "declared own-persistent"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := outputCarrierPaths(tc.root)
			want := map[string]bool{}
			for _, p := range tc.want {
				want[p] = true
			}
			for path := range got {
				if !want[path] {
					t.Errorf("sweep counted `%s` as an --output carrier; want only %v", path, tc.want)
				}
			}
			for path := range want {
				if !got[path] {
					t.Errorf("sweep missed --output carrier `%s`; found %v", path, sortedKeys(got))
				}
			}
		})
	}
}

func sortedKeys(m map[string]bool) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// TestOutputFlagHelpNamesTheAcceptedValues: the flag's help must not offer a value the validator
// rejects, and every carrier registers the SAME string — the help is where an operator reads the
// accepted set before the rejection teaches it to them.
func TestOutputFlagHelpNamesTheAcceptedValues(t *testing.T) {
	root := newRootCmd()
	for _, c := range outputCarriers() {
		cmd := root
		for _, name := range strings.Split(c.path, " ") {
			cmd = findCmd(t, cmd, name)
		}
		// Resolved the way carriesOutput does — LocalFlags/InheritedFlags, not cmd.Flags(), which
		// is not the effective set on an unexecuted tree.
		flag := cmd.LocalFlags().Lookup("output")
		if flag == nil {
			flag = cmd.InheritedFlags().Lookup("output")
		}
		if flag == nil {
			t.Fatalf("kc %s must carry --output", c.path)
		}
		if flag.Usage != outputFlagUsage {
			t.Errorf("kc %s --output help = %q, want the shared %q", c.path, flag.Usage, outputFlagUsage)
		}
		for _, want := range []string{outputHuman, outputJSON} {
			if !strings.Contains(flag.Usage, want) {
				t.Errorf("kc %s --output help does not name the accepted value %q: %q", c.path, want, flag.Usage)
			}
		}
	}
}
