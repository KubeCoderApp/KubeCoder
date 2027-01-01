package projectcli

import (
	"cmp"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
)

// DefaultLogDir is where the CLI keeps each run's full output, one file per run (Deps.LogDir).
const DefaultLogDir = "/tmp/kc/project"

// DefaultTail is how many trailing lines of a passing statement's output the CLI prints under its
// status line unless `--tail` says otherwise (Deps.Tail).
const DefaultTail = 5

// logKeep is how many run logs a run leaves in LogDir when it prunes it, counted across every verb
// and every session of the env: a pod that is up for days under unattended runs must not fill its
// ephemeral storage, and parallel sessions each still find the file their own footer names.
const logKeep = 20

// tailReadLimit caps how much of a statement's output the tail reads back, so a tail of a few lines
// never loads a multi-megabyte line; the first line of a capped read is partial and is dropped.
const tailReadLimit = 64 << 10

// tailIndent sets a tail line off from the status lines, so the marker grid stays scannable.
const tailIndent = "    "

// region is one statement's combined output: the bytes [start, end) of r — a stretch of the run's
// log file, or the buffered output itself when the run has no log.
type region struct {
	r          io.ReaderAt
	start, end int64
}

// dump writes the region verbatim, guaranteeing a trailing newline so a status line never runs onto
// the same line as the previous command's output. An empty region is nothing to dump.
func (g region) dump(w io.Writer) {
	if g.end <= g.start {
		return
	}
	io.Copy(w, io.NewSectionReader(g.r, g.start, g.end-g.start))
	last := make([]byte, 1)
	if _, err := g.r.ReadAt(last, g.end-1); err != nil || last[0] != '\n' {
		io.WriteString(w, "\n")
	}
}

// tail returns the region's last n lines, trailing blank lines dropped. A line that redraws itself
// with carriage returns (a progress bar) keeps only its last redraw — what a terminal would show —
// so the line cannot overwrite its own indent.
func (g region) tail(n int) []string {
	if n <= 0 || g.end <= g.start {
		return nil
	}
	from := max(g.start, g.end-tailReadLimit)
	buf := make([]byte, g.end-from)
	if _, err := g.r.ReadAt(buf, from); err != nil && err != io.EOF {
		return nil
	}
	text := strings.TrimRight(string(buf), " \t\r\n")
	if text == "" {
		return nil
	}
	lines := strings.Split(text, "\n")
	if from > g.start && len(lines) > 1 {
		lines = lines[1:]
	}
	if len(lines) > n {
		lines = lines[len(lines)-n:]
	}
	for i, l := range lines {
		l = strings.TrimRight(l, "\r")
		lines[i] = l[strings.LastIndexByte(l, '\r')+1:]
	}
	return lines
}

// writeTail prints a passing statement's tail under its status line, each line indented by
// tailIndent; a blank line stays blank rather than carrying trailing spaces.
func writeTail(w io.Writer, lines []string) {
	for _, l := range lines {
		if l == "" {
			io.WriteString(w, "\n")
			continue
		}
		io.WriteString(w, tailIndent+l+"\n")
	}
}

// runLog is one run's full output on disk: `<verb>-<UTC timestamp>-<pid>.log` in Deps.LogDir, every
// statement's combined output streamed into it in turn behind a header naming the statement and
// followed by its status line, and the run's exit status last. The file is opened at the run's first
// statement, so a run that runs nothing leaves none, and its path is printed as it opens — before that
// statement, so a run its caller kills mid-statement has still named it. With LogDir unset — the remote fan-out and the
// pod-start setup walk — or when the file cannot be opened, each statement's output is buffered
// instead, exactly as before the log existed.
type runLog struct {
	d    Deps
	verb string
	f    *os.File
	path string
	off  bool // buffer instead: LogDir is unset, or opening the file failed
}

func newRunLog(d Deps, verb string) *runLog {
	return &runLog{d: d, verb: verb, off: d.LogDir == ""}
}

// run runs one statement and returns its combined output as a region to read back. The log is
// opened first (open), or the output is buffered.
func (l *runLog) run(prefix string, spec wexec.Spec) (region, error) {
	if l.f == nil {
		out, err := l.d.Runner.Run(spec)
		return region{r: strings.NewReader(out), end: int64(len(out))}, err
	}

	fmt.Fprintf(l.f, "==> %s <==\n", prefix)
	start, _ := l.f.Seek(0, io.SeekCurrent)
	// Hiding the *os.File makes os/exec hand the child a pipe: a child that reopens /dev/stderr (`tee
	// /dev/stderr`) would otherwise truncate the log and write behind this offset.
	spec.Output = struct{ io.Writer }{l.f}
	_, err := l.d.Runner.Run(spec)
	end, _ := l.f.Seek(0, io.SeekCurrent)
	if end > start {
		last := make([]byte, 1)
		if _, rerr := l.f.ReadAt(last, end-1); rerr == nil && last[0] != '\n' {
			io.WriteString(l.f, "\n")
		}
	}
	return region{r: l.f, start: start, end: end}, err
}

// status writes a statement's status line under its output, and the blank line that sets it off from
// the next statement's header. A run without a log writes nothing.
func (l *runLog) status(line string) {
	if l.f == nil {
		return
	}
	io.WriteString(l.f, line+"\n\n")
}

// open creates the run's log file and names it on Out, `full output: <path>`; once it is open, or
// when it is off, it does nothing. A failure is one warning on Err, and the run carries on buffering.
func (l *runLog) open() {
	if l.f != nil || l.off {
		return
	}
	name := fmt.Sprintf("%s-%s-%d.log", l.verb, l.d.Now().UTC().Format("20060102T150405Z"), l.d.Pid)
	path := filepath.Join(l.d.LogDir, name)
	err := os.MkdirAll(l.d.LogDir, 0o755)
	if err == nil {
		l.f, err = os.OpenFile(path, os.O_RDWR|os.O_CREATE|os.O_EXCL, 0o644)
	}
	if err != nil {
		fmt.Fprintf(l.d.Err, "kc project: cannot keep this run's output in %s (%v); it is buffered instead and no log file is written\n", l.d.LogDir, err)
		l.off = true
		return
	}
	l.path = path
	fmt.Fprintf(l.d.Out, "full output: %s\n", l.path)
}

// finish writes the run's exit status as the log's last line, closes the log, prunes LogDir to the
// newest logKeep files, and names the file again in the run's footer. A run without a log prints no
// footer.
func (l *runLog) finish(code int) {
	if l.f == nil {
		return
	}
	fmt.Fprintf(l.f, "exit status: %d\n", code)
	l.f.Close()
	pruneLogs(l.d.LogDir, l.path)
	fmt.Fprintf(l.d.Out, "full output: %s\n", l.path)
}

// pruneLogs removes all but the newest logKeep `*.log` files in dir, by modification time, never
// removing keep — the file this run's footer names, which a parallel run's long silent statement could
// otherwise age past the cut. Pruning is best-effort: a file another run removed first is skipped.
func pruneLogs(dir, keep string) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	type logFile struct {
		path string
		mod  time.Time
	}
	var logs []logFile
	for _, e := range entries {
		if !e.Type().IsRegular() || !strings.HasSuffix(e.Name(), ".log") {
			continue
		}
		info, err := e.Info()
		if err != nil {
			continue
		}
		logs = append(logs, logFile{path: filepath.Join(dir, e.Name()), mod: info.ModTime()})
	}
	slices.SortFunc(logs, func(a, b logFile) int {
		if c := b.mod.Compare(a.mod); c != 0 {
			return c
		}
		return cmp.Compare(b.path, a.path)
	})
	for i, f := range logs {
		if i >= logKeep && f.path != keep {
			os.Remove(f.path)
		}
	}
}
