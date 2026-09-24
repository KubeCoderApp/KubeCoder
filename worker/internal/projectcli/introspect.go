package projectcli

// The two introspection verbs of `kc project` (slice 074 task 03, WK-08/09/10/14). They reuse the
// shared reader (Load), the parsed Manifest, and ResolveCwd from this package — they never re-parse
// YAML or run subprocesses. `list` is the component-keyed primitive (name / cwd / description in
// file order); `info` is the token-lean, verb-keyed capability map an in-pod agent reads to learn
// what automation a repo exposes. They differ deliberately on an absent manifest: `list` fails loud
// and non-zero like the execution verbs (WK-14), while `info` is the sole verb that treats absence
// as a normal exit-0 informational outcome (WK-10).

import (
	"encoding/json"
	"fmt"
	"path/filepath"
	"strings"
	"unicode/utf8"
)

// infoVerbs pins the verb order of the `info` capability map (setup → build → test → lint), matching
// the execution-verb order and the slice.md sketch.
var infoVerbs = []string{VerbSetup, VerbBuild, VerbTest, VerbLint}

// listEntry is the per-component JSON render shape for `kc project list --output=json`: the same
// name / effective cwd / description the human columns carry, as single-word lowercase keys. It is a
// LOCAL projectcli struct, NOT a generated contract — `kc project list` is pure-local (it never
// contacts the daemon/controller/Kubernetes), so its JSON is a machine-readable local CLI format,
// not a documented wire surface.
type listEntry struct {
	Name        string `json:"name"`
	Cwd         string `json:"cwd"`
	Description string `json:"description"`
}

// RunList renders the component-keyed introspection primitive (WK-08): one row per component with its
// name, effective cwd, and description, in `projects:` file order. jsonOutput (--output=json) swaps
// the human columns for a bare JSON array of {name, cwd, description} objects (an empty manifest →
// `[]`), mirroring `kc session status --output=json`; the error paths are identical across formats.
// An absent manifest is a loud, non-zero error like the execution verbs (WK-14 — NOT info's exit-0
// case); a malformed manifest is the shared loud error. It returns the process exit code and never
// calls os.Exit.
func RunList(d Deps, jsonOutput bool) int {
	m, found, err := Load(d)
	if err != nil {
		fmt.Fprintln(d.Err, "kc project:", err)
		return exitError
	}
	if !found {
		fmt.Fprintln(d.Err, notSetUpErr(d.Pwd))
		return exitError
	}

	if jsonOutput {
		// A bare array in file order, cwd the effective ResolveCwd value; an empty manifest is `[]`
		// (a non-nil zero-length slice encodes to `[]`, not `null`), NOT the human "no components"
		// line. Two-space indent mirrors the status command's json branch.
		entries := make([]listEntry, len(m.Components))
		for i, c := range m.Components {
			entries[i] = listEntry{Name: c.Name, Cwd: ResolveCwd(d.Pwd, c), Description: c.Description}
		}
		enc := json.NewEncoder(d.Out)
		enc.SetIndent("", "  ")
		if err := enc.Encode(entries); err != nil {
			fmt.Fprintln(d.Err, "kc project: failed to encode component list:", err)
			return exitError
		}
		return 0
	}

	if len(m.Components) == 0 {
		fmt.Fprintln(d.Out, "no components declared in .kubecoder/project.yaml")
		return 0
	}

	// Two hand-rolled aligned columns (name, cwd); the free-text description trails unpadded. cwd is
	// the effective working directory the runner would use (ResolveCwd), so `list` and the execution
	// verbs agree on where each component runs.
	cwds := make([]string, len(m.Components))
	nameW, cwdW := 0, 0
	for i, c := range m.Components {
		cwds[i] = ResolveCwd(d.Pwd, c)
		if n := utf8.RuneCountInString(c.Name); n > nameW {
			nameW = n
		}
		if n := utf8.RuneCountInString(cwds[i]); n > cwdW {
			cwdW = n
		}
	}
	for i, c := range m.Components {
		line := fmt.Sprintf("%-*s  %-*s  %s", nameW, c.Name, cwdW, cwds[i], c.Description)
		fmt.Fprintln(d.Out, strings.TrimRight(line, " "))
	}
	return 0
}

// RunInfo renders the verb-keyed capability map (WK-09): a one-line header naming the repo, a blank
// line, then one line per verb listing the components (file order) that implement it — a component
// "implements" a verb when it has at least one statement for it. It is the inverse of `list` and is
// kept byte-spare (no usage prose, no flag docs) so an agent needs neither a manual nor `--help`. An
// absent manifest is a plain "not set up" report on stdout with exit 0 (WK-10 — the one place absence
// is a normal outcome); a malformed manifest is the shared loud, non-zero error.
func RunInfo(d Deps) int {
	m, found, err := Load(d)
	if err != nil {
		fmt.Fprintln(d.Err, "kc project:", err)
		return exitError
	}
	if !found {
		// WK-10: absence is a normal informational outcome for `info` alone — a plain report on
		// stdout, exit 0, so an agent tells "no automation configured" apart from "command broken".
		fmt.Fprintf(d.Out, "This project is not set up: no .kubecoder/project.yaml found in %s, so no build/test automation is configured.\n", d.Pwd)
		return 0
	}

	fmt.Fprintln(d.Out, infoHeader(d.Pwd))
	fmt.Fprintln(d.Out)

	labelW := 0
	for _, v := range infoVerbs {
		if n := utf8.RuneCountInString(v) + 1; n > labelW { // +1 for the trailing ':'
			labelW = n
		}
	}
	any := false
	for _, verb := range infoVerbs {
		var comps []string
		for _, c := range m.Components {
			if len(c.Statements(verb)) > 0 {
				comps = append(comps, c.Name)
			}
		}
		if len(comps) == 0 {
			// A verb no component implements is omitted entirely — terser than an empty line.
			continue
		}
		any = true
		fmt.Fprintf(d.Out, "- %-*s %s\n", labelW, verb+":", strings.Join(comps, ", "))
	}
	if !any {
		// Present but declares no runnable verb (e.g. an empty or metadata-only manifest): still a
		// normal exit-0 outcome, reported plainly rather than as a bare header.
		fmt.Fprintln(d.Out, "(no build/test automation declared)")
	}
	return 0
}

// infoHeader builds the `info` header line naming the repo. The name is the base name of the repo
// root (the process cwd in-pod), matching the slice.md sketch's "KubeCoder …"; a rootless/empty pwd
// falls back to a generic header.
func infoHeader(pwd string) string {
	name := filepath.Base(pwd)
	if name == "." || name == "/" || name == "" {
		return "Project build and test automation:"
	}
	return name + " project build and test automation:"
}
