// Package projectcli is the pure-local `kc project` command core (slice 074, D148): it reads the
// per-repo build-unit manifest `.kubecoder/project.yaml` and runs each selected component's
// curated setup/build/test/lint statements as subprocesses. It is a short-lived foreground CLI
// mode of the worker binary (see docs/binary-modes.md) with NO worker daemon, controller, or
// Kubernetes contact — the `cexec` local-file read is the direct precedent for a daemon-free
// pure-local subcommand. It prints to Out/Err (never slog — the CLI convention) and returns a
// process exit code; it NEVER calls os.Exit.
//
// This package owns the reader + parsed-manifest shape (manifest.go) and the execution runner
// (this file); the `list`/`info` introspection verbs (slice 074 task 03) reuse Load, Manifest, and
// ResolveCwd from here. Every external effect — the project.yaml byte source, the subprocess
// runner, the working directory, the run-log directory and the clock and pid that name its file — is
// an injectable seam on Deps so the runner is unit-tested with fakes and a temporary log directory:
// no real subprocesses.
package projectcli

import (
	"fmt"
	"io"
	"path/filepath"
	"strings"
	"time"
	"unicode/utf8"

	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
)

// The execution verbs. Their values are the cobra subcommand names AND the manifest field selector
// keys (Component.Statements), so the two never drift.
const (
	VerbSetup = "setup"
	VerbBuild = "build"
	VerbTest  = "test"
	VerbLint  = "lint"
)

// rootComponent is the reserved component key meaning "the repo itself" (its default cwd is the
// repo root, not a same-named subfolder).
const rootComponent = "root"

// IsExecVerb reports whether verb is one of the four execution verbs (setup/build/test/lint). It is
// the membership test the remote surface-③ POST /projects/{verb} endpoint validates its path
// parameter against — an unknown verb is a 404 before any repo is touched.
func IsExecVerb(verb string) bool {
	switch verb {
	case VerbSetup, VerbBuild, VerbTest, VerbLint:
		return true
	}
	return false
}

// ContinuesAfterFailure reports whether a failing statement lets the run carry on to the next one
// instead of ending it. It is true for `lint` and `test`, whose statements are independent checks
// whose results are ALL wanted, and false for `setup` and `build`, whose statements are ordered
// (install, then build) so everything after a failure would run against a broken tree. It is the
// single per-verb decision both levels read: the statement loop here (runComponents) and the remote
// fan-out's repo loop (internal/projects), which under-counts the same way if it stops early.
func ContinuesAfterFailure(verb string) bool {
	switch verb {
	case VerbTest, VerbLint:
		return true
	}
	return false
}

// ReportsNothingRan reports whether a run of verb that ran no statement exits ExitNothingRan rather
// than 0. It is false for `setup` alone, whose nothing-to-do run stays a success both here and in
// the pod-start setup walk that shares this runner. Both levels read it: runComponents, and the
// remote fan-out (internal/projects) for a run where no repo ran anything.
func ReportsNothingRan(verb string) bool {
	return verb != VerbSetup
}

// statusTag is one status marker: the literal text, plus the SGR sequence it is wrapped in on a
// colour-capable writer. Colour never enters the layout — statusLine measures text alone.
type statusTag struct {
	text  string
	color string
}

// The basic-ANSI (16-colour) SGR sequences the markers carry. Basic ANSI is the weakest profile
// colorprofile reports as colour-capable, so any writer Deps.Color is true for renders these as
// written — there is no downsampling step anywhere on the path.
const (
	sgrGreen = "\x1b[32m"
	sgrRed   = "\x1b[31m"
	sgrReset = "\x1b[0m"
)

// render returns the marker as written: the bare text, or the text wrapped in its colour and the
// reset when the writer renders colour.
func (t statusTag) render(color bool) string {
	if !color {
		return t.text
	}
	return t.color + t.text + sgrReset
}

// Terse init.d-style status tags (WK-04). The two tag texts are the same length, so one padding
// rule column-aligns both.
var (
	statusOK     = statusTag{text: "[  OK  ]", color: sgrGreen}
	statusFailed = statusTag{text: "[FAILED]", color: sgrRed}
)

// The status-line layout constants (WK-04):
//   - statusGap is the fixed gap between the prefix and the tag in the NO-TTY layout — the
//     fallback whenever Deps.Width carries no usable width (a pipe, a redirect, the remote fan-out,
//     a test). It is the historical layout and stays byte-for-byte what it was.
//   - statusMinGap is the smallest gap the right-aligned layout will squeeze the padding down to;
//     a prefix so long that even this gap does not fit falls back rather than overlapping the tag,
//     computing negative padding, or truncating the statement.
//   - statusTrailing is the column kept free after the closing `]` in the right-aligned layout, so
//     the tag ends one column short of the right edge.
const (
	statusGap      = "    "
	statusMinGap   = 1
	statusTrailing = 1
)

// Exit codes owned by the runner (surfaced verbatim through the cli-layer `exit` seam):
//   - ExitNothingRan (3): a build, test or lint whose requested scope held no statement for the
//     verb — every selected component skipped (ReportsNothingRan). Neither a pass nor a failure;
//     a failing statement never yields it, since every statement failure collapses to exitError.
//   - exitUsage (2): an unknown component named positionally or in `--project` — a usage-style error
//     raised before any statement runs.
//   - exitError (1): an absent project.yaml (WK-13), a malformed project.yaml, or any non-zero
//     statement (WK-02).
const (
	ExitNothingRan = 3
	exitUsage      = 2
	exitError      = 1
)

// notSetUpErr is the loud, non-zero absent-file error shared by the execution verbs (WK-13) and
// `kc project list` (WK-14), naming dir, the directory searched. It points the reader at `kc project
// info` — the sole verb that treats an absent manifest as a normal exit-0 informational outcome.
func notSetUpErr(dir string) string {
	return "kc project: this project is not set up — no .kubecoder/project.yaml found in " + dir + " (run `kc project info`)"
}

// Deps are the injectable seams the runner depends on. Production wires the real byte source +
// OSRunner + working directory (NewDeps); tests inject a faked source, a faked wexec.Runner, and
// buffer writers.
type Deps struct {
	// Source returns the raw `.kubecoder/project.yaml` bytes; ok=false means the file is absent
	// (the "project not set up" signal — WK-13/WK-10). Any read error collapses to ok=false,
	// mirroring cexec's Activation seam.
	Source func() (data []byte, ok bool)
	// Runner runs one statement per call (Shell:true, cwd = the component's resolved cwd) and
	// returns the combined captured output plus a non-nil error on a non-zero exit (the advisory
	// setup runner's seam). When the run keeps a log (LogDir), the spec carries the log file as
	// Spec.Output and the output is streamed there instead.
	Runner wexec.Runner
	// Pwd is the repo root (the process working directory), the base ResolveCwd joins relative
	// component cwds against.
	Pwd string
	// Env is the environment every statement's subprocess runs with. Its zero value (nil) hands the
	// child a nil env, which inherits the calling process's own — what the `kc project` CLI and the
	// remote /projects fan-out both want, since each already runs as the principal whose home the
	// statements should use. The worker's pod-start project walk (internal/setup) is the caller that
	// sets it: it runs inside the daemon, so it pins HOME to the env's home, which is what decides
	// where a walked checkout's caches and configs land.
	Env []string
	// Out is the terse init.d transcript sink (status lines, skip notes, tails, dumped command
	// output, the log's path at its start and in the footer); Err is the hard-error sink
	// (absent/malformed/unknown-component) and takes the warning of a log file that cannot be
	// written.
	Out io.Writer
	Err io.Writer
	// Width is the terminal width (columns) the status markers are right-aligned at (WK-04). It is
	// resolved ONCE, at construction (NewDeps, from the real terminal) — there is no resize
	// handling, and the render path NEVER reaches for a terminal itself. Its zero value means "no
	// usable width" and selects the fixed-gap fallback layout, so every no-TTY caller gets the
	// historical bytes for free: NewDepsForRepo (the remote /projects fan-out, whose transcript is a
	// wire payload and must never become terminal-width-dependent) never sets it, and neither does a
	// test's Deps literal.
	Width int
	// Color is true when Out renders colour, and is the ONLY input to whether the status markers are
	// coloured. Like Width it is resolved ONCE, at construction (NewDeps, through colorprofile) — the
	// render path never inspects a terminal or the environment. Its zero value is uncoloured, so
	// every non-terminal caller keeps the historical bytes for free: NewDepsForRepo (the remote
	// /projects fan-out, whose transcript is a wire payload) never sets it, and neither does a test's
	// Deps literal.
	Color bool
	// LogDir is where each run streams its statements' full output, one
	// `<verb>-<UTC timestamp>-<pid>.log` per run, pruned after the run to the newest 20 files and
	// named as it opens and in the run's footer (runLog). Its zero value keeps no log: each
	// statement's output is buffered, and no path is printed. Only NewDeps sets it — the fan-out's transcript is a wire
	// payload whose callers cannot open a file in this pod, and the pod-start setup walk keeps its
	// own transcript.
	LogDir string
	// Tail is how many trailing lines of a passing statement's output are printed under its status
	// line, indented; zero prints none. NewDeps sets DefaultTail and the CLI's `--tail` overrides it;
	// NewDepsForRepo leaves it zero, so the wire transcript stays the status lines alone.
	Tail int
	// Now and Pid name the run's log file; NewDeps wires the clock and the process id.
	Now func() time.Time
	Pid int
}

// Load reads and strict-parses the manifest. It returns (manifest, found, err): found=false means
// an absent file (Source ok=false) — the caller decides whether that is an error (execution verbs,
// list) or a normal outcome (info); a non-nil err is a malformed file. It is the shared reader the
// execution verbs and the introspection verbs (task 03) both consume.
func Load(d Deps) (m *Manifest, found bool, err error) {
	data, ok := d.Source()
	if !ok {
		return nil, false, nil
	}
	m, err = parse(data)
	if err != nil {
		return nil, true, err
	}
	return m, true, nil
}

// RunVerb is the execution entrypoint for setup/build/test/lint: it loads the manifest, resolves
// the component selection, and runs the selected components' statements in file order, stopping
// at the first failure or running on past it per ContinuesAfterFailure.
// It returns the process exit code and never calls os.Exit. selected is the accumulated component
// names — positional arguments and comma-split `--project` values alike (empty = all components);
// verbose relays every command's raw output (WK-05).
func RunVerb(d Deps, verb string, selected []string, verbose bool) int {
	m, found, err := Load(d)
	if err != nil {
		fmt.Fprintln(d.Err, "kc project:", err)
		return exitError
	}
	if !found {
		// WK-13: absent file is a loud, non-zero failure for the execution verbs — distinct from
		// `info`'s exit-0 "not set up" outcome and from the malformed-file error above.
		fmt.Fprintln(d.Err, notSetUpErr(d.Pwd))
		return exitError
	}

	comps, err := m.selectComponents(selected)
	if err != nil {
		fmt.Fprintln(d.Err, "kc project:", err)
		return exitUsage
	}

	return runComponents(d, verb, comps, verbose)
}

// RunManifest runs verb for the selected components of an ALREADY-PARSED manifest, writing the terse
// transcript into d.Out/d.Err and returning the process exit code (never os.Exit). It is the fan-out
// entry point the env-wide remote endpoints (slice 076) use: the caller has already Loaded each
// repo's manifest — so it skips repos without a manifest and detects a `--project` component present
// in NO repo before running — and RunManifest then reuses the SAME selection + statement runner as
// RunVerb without re-reading the file. selected empty = all components (file order).
func RunManifest(d Deps, m *Manifest, verb string, selected []string) int {
	comps, err := m.selectComponents(selected)
	if err != nil {
		fmt.Fprintln(d.Err, "kc project:", err)
		return exitUsage
	}
	return runComponents(d, verb, comps, false)
}

// runComponents runs each component's statements for verb in order (WK-02): a component with no
// statements for the verb is a one-line skip note, not a status line (WK-03); each statement prints
// one terse status line (WK-04) and, on failure, dumps that command's output. A failure ends the run
// unless ContinuesAfterFailure(verb), in which case every remaining statement of this and every
// later component still runs and the accumulated exit code is non-zero. The success path is
// untouched by that choice: a passing statement prints its marker and the last Deps.Tail lines of
// its output (all of it under verbose). Each status line's `<component>: <statement>` half is printed
// before its statement runs and the marker after it. When the run keeps a log, its path is printed
// as it opens, before the first statement, every status line goes into it too, and on every exit
// path the log ends with the exit status and the footer names the file again. When
// every component skipped, the code is ExitNothingRan where ReportsNothingRan(verb); otherwise it
// comes from the components that ran. A component whose setup passed is stamped with its dependency
// manifests, and a test run warns, before a component's statements, when they changed since
// (setupstamp.go).
func runComponents(d Deps, verb string, comps []Component, verbose bool) int {
	log := newRunLog(d, verb)
	code := runStatements(d, verb, comps, verbose, log)
	log.finish(code)
	return code
}

// runStatements is runComponents' statement loop, each statement's output going through log.
func runStatements(d Deps, verb string, comps []Component, verbose bool, log *runLog) int {
	code := 0
	ran := false
	for _, c := range comps {
		stmts := c.Statements(verb)
		if len(stmts) == 0 {
			fmt.Fprintf(d.Out, "%s: no %s statements — skipped\n", c.Name, verb)
			continue
		}
		ran = true
		cwd := ResolveCwd(d.Pwd, c)
		if verb == VerbTest {
			warnStaleSetup(d, c.Name, cwd)
		}
		for _, stmt := range stmts {
			writeStart(d, log, c.Name, stmt)
			out, err := log.run(statusPrefix(c.Name, stmt), wexec.Spec{Args: []string{stmt}, Cwd: cwd, Env: d.Env, Shell: true})
			if err != nil {
				writeStatus(d, log, c.Name, stmt, statusFailed)
				out.dump(d.Out)
				if !ContinuesAfterFailure(verb) {
					return exitError
				}
				code = exitError
				continue
			}
			writeStatus(d, log, c.Name, stmt, statusOK)
			if verbose {
				out.dump(d.Out)
			} else {
				writeTail(d.Out, out.tail(d.Tail))
			}
		}
		// Reached only when every statement passed: setup returns at its first failure.
		if verb == VerbSetup {
			recordSetup(d.Pwd, c.Name, cwd)
		}
	}
	if !ran && ReportsNothingRan(verb) {
		return ExitNothingRan
	}
	return code
}

// selectComponents resolves the component selection to a subset of components in FILE order (not
// selection order — WK-02 runs in file order). An empty selection is all components. An empty token
// (a trailing comma in a comma-list) is ignored; a token that names no component is a clear error
// listing the known names, raised before any statement runs (WK-06).
func (m *Manifest) selectComponents(selected []string) ([]Component, error) {
	want := map[string]bool{}
	for _, s := range selected {
		if s != "" {
			want[s] = true
		}
	}
	if len(want) == 0 {
		return m.Components, nil
	}

	out := make([]Component, 0, len(want))
	seen := map[string]bool{}
	for _, c := range m.Components {
		if want[c.Name] {
			out = append(out, c)
			seen[c.Name] = true
		}
	}

	var unknown []string
	for _, s := range selected {
		if s != "" && !seen[s] {
			unknown = append(unknown, s)
		}
	}
	if len(unknown) > 0 {
		return nil, fmt.Errorf("unknown component(s): %s (known: %s)",
			strings.Join(unknown, ", "), strings.Join(m.Names(), ", "))
	}
	return out, nil
}

// Names lists the component names in file order — the unknown-component error message's "known:"
// list, and the candidates shell completion offers for a component name.
func (m *Manifest) Names() []string {
	out := make([]string, len(m.Components))
	for i, c := range m.Components {
		out[i] = c.Name
	}
	return out
}

// ResolveCwd resolves a component's effective working directory against the repo root. An explicit
// `cwd` wins (absolute verbatim, else joined under repoRoot); an absent `cwd` defaults to the
// component key — `root` is the repo root itself, every other key is a same-named subfolder. It is
// exported so task 03's `list` renders the same effective cwd the runner uses.
func ResolveCwd(repoRoot string, c Component) string {
	if c.Cwd != "" {
		if filepath.IsAbs(c.Cwd) {
			return c.Cwd
		}
		return filepath.Join(repoRoot, c.Cwd)
	}
	if c.Name == rootComponent {
		return repoRoot
	}
	return filepath.Join(repoRoot, c.Name)
}

// writeStart opens the run's log, which names its file the first time, and prints the statement's
// half of its status line, `<component>: <statement>`, before the statement runs: a run its caller
// kills mid-statement has already named its log and the statement it was in (KC-218). writeStatus
// completes the line.
func writeStart(d Deps, log *runLog, name, stmt string) {
	log.open()
	io.WriteString(d.Out, statusPrefix(name, stmt))
}

// writeStatus completes the status line writeStart began (WK-04) on d.Out, at the caller's terminal
// width and colour capability (Deps.Width, Deps.Color) — see statusLine for the two layouts — and
// writes the whole line into the run log in the fixed-gap layout, uncoloured.
func writeStatus(d Deps, log *runLog, name, stmt string, tag statusTag) {
	io.WriteString(d.Out, statusMarker(d.Width, d.Color, statusPrefix(name, stmt), tag)+"\n")
	log.status(statusLine(0, false, name, stmt, tag))
}

// statusLine renders one status line `<component>: <statement>` + gap + tag, init.d-style. With a
// usable width the tag is RIGHT-ALIGNED at it: the padding is stretched so the closing `]` lands
// one column short of the right edge (a single space follows it), which puts every marker — both
// tags, whatever the statement's length — in the same column. Without one (width 0, a degenerate
// width, or a prefix too long for even statusMinGap to fit) the fixed statusGap layout is used
// verbatim: the statement is never truncated and the padding is never negative; the marker simply
// runs past the right edge and the terminal wraps it. It is pure over its arguments — the width and
// the colour decision arrive from Deps, resolved by the constructor, never read from a terminal here.
//
// color wraps the tag in its SGR pair and changes nothing else: the padding is computed over the
// tag's TEXT, so a coloured line and an uncoloured one place the marker in the same column and an
// uncoloured line is byte-for-byte what it was.
//
// width is a terminal COLUMN count, so the prefix and the tag are measured in runes — a statement
// straight from the user's project.yaml may hold multi-byte runes. Rune count, not display width:
// East-Asian wide characters and combining marks count as one column each.
func statusLine(width int, color bool, name, stmt string, tag statusTag) string {
	prefix := statusPrefix(name, stmt)
	return prefix + statusMarker(width, color, prefix, tag)
}

// statusPrefix is a status line's first half, `<component>: <statement>`.
func statusPrefix(name, stmt string) string {
	return name + ": " + stmt
}

// statusMarker is what follows prefix on its status line: the padding and the tag, laid out as
// statusLine describes.
func statusMarker(width int, color bool, prefix string, tag statusTag) string {
	pad := width - statusTrailing - utf8.RuneCountInString(tag.text) - utf8.RuneCountInString(prefix)
	if pad < statusMinGap {
		return statusGap + tag.render(color)
	}
	return strings.Repeat(" ", pad) + tag.render(color) + strings.Repeat(" ", statusTrailing)
}
