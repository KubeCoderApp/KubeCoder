// Package timercli is the testable decision/output/exit-mapping logic for `kc timer create`, `list`
// and `delete`: the timers of the pod's OWN env's project, over surface ①'s env-scoped timer routes
// with the per-env self-action token (D101). The controller resolves the project from the env's
// record, so no verb names a repo, and a timer of any other project is its 404. The verbs are
// short-lived CLI processes off the serve path and THIN clients — the controller owns every rule of
// a timer (D043). They print to Out/Err and return a process exit code; they NEVER call os.Exit.
//
// Exit codes are the lifecycle verbs' (lifecyclecli.Failure): 0 done, 3 a refusal (a create the
// controller's rules refuse, the unreadable timer store), 4 a 403, 5 unreachable — a transport
// failure or a document-less 503 — and 1 a missing precondition, an unreadable prompt, or any other
// status, an unknown timer's 404 included.
package timercli

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strings"
	"time"
	// The timer's zone is an IANA name the controller resolved; the pod's image may carry no zone
	// database, so kc embeds one.
	_ "time/tzdata"
	"unicode/utf8"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/lifecyclecli"
)

// Deps are the injectable seams the three verbs depend on. Production wires real seams (NewDeps);
// tests inject a faked or httptest-backed client, buffer writers, and (for the precondition path)
// an explicit LoadErr with a nil Client.
type Deps struct {
	// EnvId is the pod's OWN env-id (cfg.Env.EnvId, the mounted env config). It is the {envId} in
	// every route; the controller refuses any other env.
	EnvId string
	// Client is the outbound surface-① client. It is nil when LoadErr != "".
	Client controllerclient.TimerClient
	// Out is the success sink; Err is every non-zero exit's sink.
	Out io.Writer
	Err io.Writer
	// Stdin is the prompt's source under `--prompt-file -`.
	Stdin io.Reader
	// LoadErr carries a fatal precondition failure resolved at construction (NewDeps): a config.Load
	// error, or an empty env-id / controller URL / self-action token. Non-empty maps to exit 1 before
	// anything is read or dialed.
	LoadErr string
}

// CreateArgs are `kc timer create`'s flags. Exactly one of At and Cron is set — cobra refuses any
// other combination before Create runs — and every value passes to the controller verbatim.
type CreateArgs struct {
	Title           string
	At              string
	Cron            string
	Model           string
	ReasoningEffort string
	// PromptFile is the path the prompt is read from; "-" reads Stdin.
	PromptFile string
}

// Create reads the prompt, creates the timer for this env's project, and prints it.
func Create(d Deps, a CreateArgs) int {
	if d.LoadErr != "" {
		fmt.Fprintln(d.Err, d.LoadErr)
		return 1
	}
	prompt, err := readPrompt(d.Stdin, a.PromptFile)
	if err != nil {
		fmt.Fprintln(d.Err, "cannot read the prompt:", err)
		return 1
	}

	res := d.Client.CreateTimer(d.EnvId, controllerclient.CreateTimerRequest{
		Title:           a.Title,
		Prompt:          prompt,
		At:              a.At,
		Cron:            a.Cron,
		Model:           a.Model,
		ReasoningEffort: a.ReasoningEffort,
	})
	if res.Status != controllerclient.LifecycleOK {
		return lifecyclecli.Failure(d.Err, "timer create", res.LifecycleResponse)
	}

	t := res.Timer
	loc := zone(t)
	fmt.Fprintf(d.Out, "timer %s created: %s\n", t.TimerId, t.Title)
	fmt.Fprintf(d.Out, "schedule: %s\n", schedule(t, loc))
	fmt.Fprintf(d.Out, "next run: %s\n", instant(t.NextRunAt, loc))
	return 0
}

// List prints this env's project's timers: a table by default, or under --output=json (jsonOutput)
// a bare indented JSON array of each timer exactly as the controller answered it, prompt included —
// `[]` for none.
func List(d Deps, jsonOutput bool) int {
	if d.LoadErr != "" {
		fmt.Fprintln(d.Err, d.LoadErr)
		return 1
	}

	res := d.Client.ListTimers(d.EnvId)
	if res.Status != controllerclient.LifecycleOK {
		return lifecyclecli.Failure(d.Err, "timer list", res.LifecycleResponse)
	}

	if jsonOutput {
		docs := make([]json.RawMessage, len(res.Timers))
		for i, t := range res.Timers {
			docs[i] = t.Raw
		}
		enc := json.NewEncoder(d.Out)
		enc.SetIndent("", "  ")
		if err := enc.Encode(docs); err != nil {
			fmt.Fprintln(d.Err, "failed to encode the timer list:", err)
			return 1
		}
		return 0
	}

	if len(res.Timers) == 0 {
		fmt.Fprintln(d.Out, "no timers")
		return 0
	}
	renderTable(d.Out, res.Timers)
	return 0
}

// Delete deletes one of this env's project's timers by id.
func Delete(d Deps, timerId string) int {
	if d.LoadErr != "" {
		fmt.Fprintln(d.Err, d.LoadErr)
		return 1
	}

	res := d.Client.DeleteTimer(d.EnvId, timerId)
	if res.Status != controllerclient.LifecycleOK {
		return lifecyclecli.Failure(d.Err, "timer delete", res)
	}
	fmt.Fprintf(d.Out, "timer %s deleted\n", timerId)
	return 0
}

func readPrompt(stdin io.Reader, path string) (string, error) {
	var (
		b   []byte
		err error
	)
	if path == "-" {
		b, err = io.ReadAll(stdin)
	} else {
		b, err = os.ReadFile(path)
	}
	return string(b), err
}

// tableHeader names the columns. The id leads because `kc timer delete` takes it; the title trails
// as the free-text column, the `kc session list` convention.
var tableHeader = []string{"ID", "Schedule", "Next", "Last success", "Last failure", "Title"}

// renderTable writes aligned columns — widths measured over every row, header included, in runes —
// then the unpadded title, with no padding trailing any line.
func renderTable(w io.Writer, timers []controllerclient.Timer) {
	rows := make([][]string, 0, len(timers)+1)
	rows = append(rows, tableHeader)
	for _, t := range timers {
		loc := zone(t)
		rows = append(rows, []string{
			t.TimerId,
			schedule(t, loc),
			next(t, loc),
			lastSuccess(t.LastSuccess, loc),
			lastFailure(t.LastFailure, loc),
			t.Title,
		})
	}

	widths := make([]int, len(tableHeader)-1)
	for _, r := range rows {
		for i := range widths {
			widths[i] = max(widths[i], utf8.RuneCountInString(r[i]))
		}
	}
	for _, r := range rows {
		var b strings.Builder
		for i := range widths {
			fmt.Fprintf(&b, "%-*s  ", widths[i], r[i])
		}
		b.WriteString(r[len(r)-1])
		fmt.Fprintln(w, strings.TrimRight(b.String(), " "))
	}
}

// timeLayout renders an instant to the minute — a cron fires on minutes — with its offset, which
// keeps it unambiguous in whatever zone it is shown.
const timeLayout = "2006-01-02 15:04 -07:00"

// none is the cell for an instant that does not exist: a consumed one-off's next run, a run that
// never happened.
const none = "-"

// zone is the timer's own zone, the one its cron is read in, so a `0 3 * * *` timer's runs read
// 03:00. A name the embedded zone database lacks renders in UTC, which the offset still states.
func zone(t controllerclient.Timer) *time.Location {
	loc, err := time.LoadLocation(t.Timezone)
	if err != nil {
		return time.UTC
	}
	return loc
}

func instant(at *time.Time, loc *time.Location) string {
	if at == nil {
		return none
	}
	return at.In(loc).Format(timeLayout)
}

// inError is the Next cell of a one-off whose retries are used up; it has no next run.
const inError = "in error"

// next is the timer's next run. A one-off's pending retry reads `retry <n> at <time>`, the words the
// bot's and the desktop's timer rows use.
func next(t controllerclient.Timer, loc *time.Location) string {
	if t.InError {
		return inError
	}
	if t.RetryAt != nil {
		return fmt.Sprintf("retry %d at %s", t.FailedRuns, instant(t.RetryAt, loc))
	}
	return instant(t.NextRunAt, loc)
}

// schedule is `cron <expr>` or `at <time>` — the words the MCP adapter's list_timers uses.
func schedule(t controllerclient.Timer, loc *time.Location) string {
	if t.At != nil {
		return "at " + instant(t.At, loc)
	}
	return "cron " + t.Cron
}

func lastSuccess(s *controllerclient.TimerSuccess, loc *time.Location) string {
	if s == nil {
		return none
	}
	return instant(&s.StartedAt, loc)
}

// lastFailure is the run's start, then whether it was skipped or failed and the controller's reason.
func lastFailure(f *controllerclient.TimerFailure, loc *time.Location) string {
	if f == nil {
		return none
	}
	return fmt.Sprintf("%s %s (%s)", instant(&f.StartedAt, loc), f.Outcome, f.Reason)
}
