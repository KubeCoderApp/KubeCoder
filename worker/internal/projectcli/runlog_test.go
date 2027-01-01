package projectcli

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
)

// logDepsFor is depsFor with a run log in a fresh temporary directory, a fixed clock and pid, and the
// CLI's default tail — what NewDeps wires, over fakes.
func logDepsFor(t *testing.T, yaml string, r *fakeRunner) (Deps, *strings.Builder, *strings.Builder, string) {
	t.Helper()
	var out, errb strings.Builder
	dir := filepath.Join(t.TempDir(), "kc", "project")
	return Deps{
		Source: func() ([]byte, bool) { return []byte(yaml), true },
		Runner: r,
		Pwd:    "/repo",
		Out:    &out,
		Err:    &errb,
		LogDir: dir,
		Tail:   DefaultTail,
		Now:    func() time.Time { return time.Date(2026, 10, 11, 4, 5, 6, 0, time.FixedZone("CEST", 2*3600)) },
		Pid:    4242,
	}, &out, &errb, dir
}

func lines(n int, prefix string) string {
	var b strings.Builder
	for i := 1; i <= n; i++ {
		fmt.Fprintf(&b, "%s-%d\n", prefix, i)
	}
	return b.String()
}

// A passing statement prints the last Tail lines of its output under its status line, indented, with
// trailing blank lines dropped; a statement with no output prints its status line alone.
func TestRunVerbTailUnderPassingStatement(t *testing.T) {
	r := &fakeRunner{out: map[string]string{"a1": lines(8, "a1") + "\n\n", "a2": "", "b1": "only\n"}}
	d, out, _ := depsFor(twoCompFor(VerbTest), r)
	d.Tail = 3

	if code := RunVerb(d, VerbTest, nil, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	want := "alpha: a1    [  OK  ]\n" +
		"    a1-6\n    a1-7\n    a1-8\n" +
		"alpha: a2    [  OK  ]\n" +
		"beta: b1    [  OK  ]\n" +
		"    only\n"
	if out.String() != want {
		t.Errorf("transcript:\n%s\nwant:\n%s", out.String(), want)
	}
}

// A line that redraws itself keeps only its last redraw in the tail, so it cannot overwrite its own
// indent; a blank line inside the tail stays blank, with no trailing indent.
func TestTailKeepsTheLastRedrawAndBlankLines(t *testing.T) {
	r := &fakeRunner{out: map[string]string{"a1": "head\n\n10%\r50%\r100%\r\nend\n"}}
	d, out, _ := depsFor("projects:\n  alpha:\n    build: a1\n", r)
	d.Tail = 4

	RunVerb(d, VerbBuild, nil, false)
	want := "alpha: a1    [  OK  ]\n    head\n\n    100%\n    end\n"
	if out.String() != want {
		t.Errorf("transcript %q, want %q", out.String(), want)
	}
}

// Under -v the whole output is relayed once and no tail repeats it.
func TestRunVerbVerboseSkipsTheTail(t *testing.T) {
	r := &fakeRunner{out: map[string]string{"a1": "x1\nx2\n"}}
	d, out, _ := depsFor("projects:\n  alpha:\n    build: a1\n", r)
	d.Tail = 5

	RunVerb(d, VerbBuild, nil, true)
	if want := "alpha: a1    [  OK  ]\nx1\nx2\n"; out.String() != want {
		t.Errorf("transcript %q, want %q", out.String(), want)
	}
}

// With a LogDir every statement's output streams into one `<verb>-<UTC ts>-<pid>.log`, each behind a
// header naming it and followed by its status line, the exit status last; the tail and the failure
// dump are read back from the file, and the run's first and last lines name it.
func TestRunVerbStreamsIntoTheRunLog(t *testing.T) {
	r := &fakeRunner{
		fail: map[string]bool{"a2": true},
		out:  map[string]string{"a1": lines(7, "a1"), "a2": "boom-1\nboom-2", "b1": "b1-out\n"},
	}
	d, out, errb, dir := logDepsFor(t, twoCompFor(VerbTest), r)

	if code := RunVerb(d, VerbTest, nil, false); code != exitError {
		t.Fatalf("exit = %d, want %d", code, exitError)
	}
	path := filepath.Join(dir, "test-20261011T020506Z-4242.log")
	for _, s := range r.specs {
		if s.Output == nil {
			t.Errorf("statement %q was not streamed into the log", s.Args[0])
		}
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("log file: %v", err)
	}
	wantLog := "==> alpha: a1 <==\n" + lines(7, "a1") + "alpha: a1    [  OK  ]\n\n" +
		"==> alpha: a2 <==\nboom-1\nboom-2\nalpha: a2    [FAILED]\n\n" +
		"==> beta: b1 <==\nb1-out\nbeta: b1    [  OK  ]\n\n" +
		"exit status: 1\n"
	if string(data) != wantLog {
		t.Errorf("log file:\n%s\nwant:\n%s", data, wantLog)
	}
	want := "full output: " + path + "\n" +
		"alpha: a1    [  OK  ]\n" +
		"    a1-3\n    a1-4\n    a1-5\n    a1-6\n    a1-7\n" +
		"alpha: a2    [FAILED]\n" +
		"boom-1\nboom-2\n" +
		"beta: b1    [  OK  ]\n" +
		"    b1-out\n" +
		"full output: " + path + "\n"
	if out.String() != want {
		t.Errorf("transcript:\n%s\nwant:\n%s", out.String(), want)
	}
	if errb.String() != "" {
		t.Errorf("stderr = %q, want empty", errb.String())
	}
}

// A run that stops at its first failure still names its log, and the log still ends with the exit
// status.
func TestRunVerbFailFastStillNamesTheLog(t *testing.T) {
	r := &fakeRunner{fail: map[string]bool{"a1": true}, out: map[string]string{"a1": "trace\n"}}
	d, out, _, dir := logDepsFor(t, twoCompFor(VerbBuild), r)

	if code := RunVerb(d, VerbBuild, nil, false); code != exitError {
		t.Fatalf("exit = %d, want %d", code, exitError)
	}
	path := filepath.Join(dir, "build-20261011T020506Z-4242.log")
	want := "full output: " + path + "\nalpha: a1    [FAILED]\ntrace\nfull output: " + path + "\n"
	if out.String() != want {
		t.Errorf("transcript %q, want %q", out.String(), want)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("log file: %v", err)
	}
	if want := "==> alpha: a1 <==\ntrace\nalpha: a1    [FAILED]\n\nexit status: 1\n"; string(data) != want {
		t.Errorf("log file %q, want %q", data, want)
	}
}

// stallingRunner is a fakeRunner that snapshots Out as each statement starts — what a caller that
// kills the run mid-statement has already been shown.
type stallingRunner struct {
	fakeRunner
	out     *strings.Builder
	atStart []string
}

func (s *stallingRunner) Run(spec wexec.Spec) (string, error) {
	s.atStart = append(s.atStart, s.out.String())
	return s.fakeRunner.Run(spec)
}

// Before a statement runs, the console already names the run's log and the statement itself, so a run
// its caller's timeout kills mid-statement has left both (KC-218); the marker completes the same line
// once the statement ends.
func TestRunVerbNamesTheLogAndTheStatementBeforeItRuns(t *testing.T) {
	r := &stallingRunner{fakeRunner: fakeRunner{out: map[string]string{"a1": "a1-out\n"}}}
	d, out, _, dir := logDepsFor(t, twoCompFor(VerbTest), &r.fakeRunner)
	r.out = out
	d.Runner = r
	d.Width = 40

	if code := RunVerb(d, VerbTest, nil, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	head := "full output: " + filepath.Join(dir, "test-20261011T020506Z-4242.log") + "\n"
	first := head + "alpha: a1"
	second := first + strings.Repeat(" ", 22) + "[  OK  ] \n    a1-out\nalpha: a2"
	want := []string{first, second, second + strings.Repeat(" ", 22) + "[  OK  ] \nbeta: b1"}
	if len(r.atStart) != len(want) {
		t.Fatalf("ran %d statements, want %d", len(r.atStart), len(want))
	}
	for i, got := range r.atStart {
		if got != want[i] {
			t.Errorf("console as statement %d starts = %q, want %q", i+1, got, want[i])
		}
	}
}

// A statement that reopens its stderr by path (`tee /dev/stderr`) writes into a pipe, not the log
// itself: under the real runner its output still prints under [FAILED], and the log keeps the earlier
// statement and every header intact, with no hole of NUL bytes.
func TestRunVerbStatementReopeningStderrKeepsTheLog(t *testing.T) {
	const probe = "echo probe | tee /dev/stderr >/dev/null; exit 1"
	d, out, _, dir := logDepsFor(t, "projects:\n  root:\n    lint:\n      - echo first\n      - "+probe+"\n", &fakeRunner{})
	d.Runner = wexec.OSRunner{}
	d.Pwd = t.TempDir()

	if code := RunVerb(d, VerbLint, nil, false); code != exitError {
		t.Fatalf("exit = %d, want %d", code, exitError)
	}
	path := filepath.Join(dir, "lint-20261011T020506Z-4242.log")
	want := "full output: " + path + "\nroot: echo first    [  OK  ]\n    first\nroot: " + probe + "    [FAILED]\nprobe\nfull output: " + path + "\n"
	if out.String() != want {
		t.Errorf("transcript %q, want %q", out.String(), want)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("log file: %v", err)
	}
	wantLog := "==> root: echo first <==\nfirst\nroot: echo first    [  OK  ]\n\n" +
		"==> root: " + probe + " <==\nprobe\nroot: " + probe + "    [FAILED]\n\nexit status: 1\n"
	if string(data) != wantLog {
		t.Errorf("log file %q, want %q", data, wantLog)
	}
}

// The log takes each status line in the fixed-gap layout and uncoloured, whatever width and colour the
// console renders it at; a passing run ends with exit status 0, and a statement whose output lacks a
// trailing newline still puts its status line on a line of its own.
func TestRunLogStatusLinesArePlain(t *testing.T) {
	r := &fakeRunner{out: map[string]string{"a1": "no-newline"}}
	d, out, _, dir := logDepsFor(t, "projects:\n  alpha:\n    build: a1\n", r)
	d.Width, d.Color = 40, true

	if code := RunVerb(d, VerbBuild, nil, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), sgrGreen) {
		t.Fatalf("the console was not coloured:\n%q", out.String())
	}
	data, err := os.ReadFile(filepath.Join(dir, "build-20261011T020506Z-4242.log"))
	if err != nil {
		t.Fatalf("log file: %v", err)
	}
	if want := "==> alpha: a1 <==\nno-newline\nalpha: a1    [  OK  ]\n\nexit status: 0\n"; string(data) != want {
		t.Errorf("log file %q, want %q", data, want)
	}
}

// A run that runs no statement leaves no log file and prints no footer.
func TestRunVerbNothingRanLeavesNoLog(t *testing.T) {
	r := &fakeRunner{}
	d, out, _, dir := logDepsFor(t, twoCompFor(VerbBuild), r)

	if code := RunVerb(d, VerbLint, nil, false); code != ExitNothingRan {
		t.Fatalf("exit = %d, want %d", code, ExitNothingRan)
	}
	if strings.Contains(out.String(), "full output") {
		t.Errorf("a run with no statement printed a footer:\n%s", out.String())
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Errorf("log dir stat = %v, want it never created", err)
	}
}

// A log that cannot be written is one warning on stderr; the run carries on buffering, so the tail and
// the failure dump still print, and no footer names a file that does not exist.
func TestRunVerbUnwritableLogDirFallsBackToBuffering(t *testing.T) {
	r := &fakeRunner{
		fail: map[string]bool{"a2": true},
		out:  map[string]string{"a1": "a1-out\n", "a2": "boom\n", "b1": "b1-out\n"},
	}
	d, out, errb, _ := logDepsFor(t, twoCompFor(VerbTest), r)
	blocker := filepath.Join(t.TempDir(), "file")
	if err := os.WriteFile(blocker, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	d.LogDir = filepath.Join(blocker, "project")

	if code := RunVerb(d, VerbTest, nil, false); code != exitError {
		t.Fatalf("exit = %d, want %d", code, exitError)
	}
	if n := strings.Count(errb.String(), "kc project: cannot keep this run's output in "+d.LogDir); n != 1 {
		t.Errorf("stderr carries %d warnings, want 1:\n%s", n, errb.String())
	}
	for _, s := range r.specs {
		if s.Output != nil {
			t.Errorf("statement %q streamed after the log failed to open", s.Args[0])
		}
	}
	want := "alpha: a1    [  OK  ]\n    a1-out\nalpha: a2    [FAILED]\nboom\nbeta: b1    [  OK  ]\n    b1-out\n"
	if out.String() != want {
		t.Errorf("transcript %q, want %q", out.String(), want)
	}
}

// After a run the directory keeps the newest logKeep logs across every verb, this run's among them;
// anything that is not a log is left alone.
func TestRunVerbPrunesTheLogDir(t *testing.T) {
	r := &fakeRunner{}
	d, _, _, dir := logDepsFor(t, twoCompFor(VerbLint), r)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	old := time.Now().Add(-time.Hour)
	verbs := []string{VerbSetup, VerbBuild, VerbTest, VerbLint}
	for i := range 25 {
		p := filepath.Join(dir, fmt.Sprintf("%s-old-%02d.log", verbs[i%4], i))
		if err := os.WriteFile(p, nil, 0o644); err != nil {
			t.Fatal(err)
		}
		mod := old.Add(time.Duration(i) * time.Minute)
		if err := os.Chtimes(p, mod, mod); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(dir, "notes.txt"), nil, 0o644); err != nil {
		t.Fatal(err)
	}

	RunVerb(d, VerbLint, nil, false)

	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	kept := map[string]bool{}
	for _, e := range entries {
		kept[e.Name()] = true
	}
	if len(kept) != logKeep+1 {
		t.Errorf("dir holds %d entries, want %d logs + notes.txt: %v", len(kept), logKeep, kept)
	}
	if !kept["lint-20261011T020506Z-4242.log"] || !kept["notes.txt"] {
		t.Errorf("this run's log and the non-log file must survive: %v", kept)
	}
	for i := range 6 {
		if name := fmt.Sprintf("%s-old-%02d.log", verbs[i%4], i); kept[name] {
			t.Errorf("%s is among the oldest and must be pruned", name)
		}
	}
	for i := 6; i < 25; i++ {
		if name := fmt.Sprintf("%s-old-%02d.log", verbs[i%4], i); !kept[name] {
			t.Errorf("%s is among the newest and must be kept", name)
		}
	}
}

// pruneLogs never removes the file the current run names, however old it looks.
func TestPruneLogsKeepsTheCurrentRunsLog(t *testing.T) {
	dir := t.TempDir()
	base := time.Now().Add(-time.Hour)
	for i := range logKeep + 1 {
		p := filepath.Join(dir, fmt.Sprintf("test-%02d.log", i))
		if err := os.WriteFile(p, nil, 0o644); err != nil {
			t.Fatal(err)
		}
		mod := base.Add(time.Duration(i) * time.Minute)
		os.Chtimes(p, mod, mod)
	}
	keep := filepath.Join(dir, "test-00.log")

	pruneLogs(dir, keep)
	if _, err := os.Stat(keep); err != nil {
		t.Errorf("the current run's log was pruned: %v", err)
	}
}

// The tail reads back at most tailReadLimit bytes; the partial first line of a capped read is dropped,
// unless it is the only line there is.
func TestTailReadsABoundedWindow(t *testing.T) {
	long := strings.Repeat("x", tailReadLimit+100)
	g := region{r: strings.NewReader(long + "\nlast\n"), end: int64(len(long) + 6)}
	if got := g.tail(5); len(got) != 1 || got[0] != "last" {
		t.Errorf("tail = %q, want [last]", got)
	}
	g = region{r: strings.NewReader(long), end: int64(len(long))}
	if got := g.tail(5); len(got) != 1 || len(got[0]) != tailReadLimit {
		t.Errorf("tail of one long line = %d lines, want the capped line alone", len(got))
	}
}
