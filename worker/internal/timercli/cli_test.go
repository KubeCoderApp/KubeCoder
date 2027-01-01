package timercli

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

const (
	envID = "kubecoderapp-kubecoder-a3efb1"
	token = "kubecoderapp-kubecoder-a3efb1.s3cret"
)

// cronTimer is a timer read in Europe/Amsterdam (UTC+2 in September): its 01:00Z next run is 03:00
// there. It has run both ways.
const cronTimer = `{"timerId":"3f9a1c2e","repo":"KubeCoderApp/KubeCoder","title":"Nightly triage",` +
	`"prompt":"Triage the inbox.","at":null,"cron":"0 3 * * *","timezone":"Europe/Amsterdam",` +
	`"model":null,"reasoningEffort":null,"createdAt":"2026-09-10T08:00:00Z","nextRunAt":"2026-09-20T01:00:00Z",` +
	`"lastScheduledFor":"2026-09-19T01:00:00Z","running":null,` +
	`"lastSuccess":{"scheduledFor":"2026-09-18T01:00:00Z","startedAt":"2026-09-18T01:00:02Z","endedAt":"2026-09-18T01:04:00Z","envId":"e","sessionName":"s","result":"ok"},` +
	`"lastFailure":{"scheduledFor":"2026-09-19T01:00:00Z","startedAt":"2026-09-19T01:00:01Z","endedAt":"2026-09-19T01:00:01Z","outcome":"skipped","reason":"in-use","envId":null,"sessionName":null,"result":null,"judged":[]},"failedRuns":null,"retryAt":null,"inError":false}`

// oneOff has consumed its only occurrence and never succeeded. Its failure left no retry state, as
// one read from a store older than the retries does.
const oneOff = `{"timerId":"77b0","repo":"KubeCoderApp/KubeCoder","title":"Release notes","prompt":"Draft them.",` +
	`"at":"2026-09-19T07:30:00Z","cron":null,"timezone":"Europe/Amsterdam","model":"opus","reasoningEffort":"high",` +
	`"createdAt":"2026-09-18T08:00:00Z","nextRunAt":null,"lastScheduledFor":"2026-09-19T07:30:00Z","running":null,` +
	`"lastSuccess":null,` +
	`"lastFailure":{"scheduledFor":"2026-09-19T07:30:00Z","startedAt":"2026-09-19T07:30:00Z","endedAt":"2026-09-19T08:00:00Z","outcome":"failed","reason":"timeout","envId":"e","sessionName":"s","result":null,"judged":[]},"failedRuns":null,"retryAt":null,"inError":false}`

// neverRun is a fresh timer: nothing but its next run.
const neverRun = `{"timerId":"c0ffee","repo":"KubeCoderApp/KubeCoder","title":"Weekly deps","prompt":"Bump.",` +
	`"at":null,"cron":"30 9 * * 1","timezone":"Europe/Amsterdam","model":null,"reasoningEffort":null,` +
	`"createdAt":"2026-09-18T08:00:00Z","nextRunAt":"2026-09-21T07:30:00Z","lastScheduledFor":null,` +
	`"running":null,"lastSuccess":null,"lastFailure":null,"failedRuns":null,"retryAt":null,"inError":false}`

// retryPending is a one-off whose `at` run was skipped: its first retry is due an hour after that
// run ended, and is its next run.
const retryPending = `{"timerId":"d16e","repo":"KubeCoderApp/KubeCoder","title":"Digest","prompt":"Write it.",` +
	`"at":"2026-09-19T07:00:00Z","cron":null,"timezone":"Europe/Amsterdam","model":null,"reasoningEffort":null,` +
	`"createdAt":"2026-09-18T08:00:00Z","nextRunAt":"2026-09-19T08:00:05Z","lastScheduledFor":"2026-09-19T07:00:00Z","running":null,` +
	`"lastSuccess":null,` +
	`"lastFailure":{"scheduledFor":"2026-09-19T07:00:00Z","startedAt":"2026-09-19T07:00:00Z","endedAt":"2026-09-19T07:00:05Z","outcome":"skipped","reason":"no-environment","envId":null,"sessionName":null,"result":null,"judged":[]},` +
	`"failedRuns":1,"retryAt":"2026-09-19T08:00:05Z","inError":false}`

// retryInFlight is a one-off whose second retry is running: the retry was consumed as its run
// started, so no retry is pending and it has no next run.
const retryInFlight = `{"timerId":"9a7e","repo":"KubeCoderApp/KubeCoder","title":"Purge","prompt":"Purge it.",` +
	`"at":"2026-09-19T02:00:00Z","cron":null,"timezone":"Europe/Amsterdam","model":null,"reasoningEffort":null,` +
	`"createdAt":"2026-09-18T08:00:00Z","nextRunAt":null,"lastScheduledFor":"2026-09-19T04:20:00Z",` +
	`"running":{"scheduledFor":"2026-09-19T04:20:00Z","startedAt":"2026-09-19T04:20:01Z","envId":"e","sessionName":"s","startedEnvironment":false,"queuedUntil":null},` +
	`"lastSuccess":null,` +
	`"lastFailure":{"scheduledFor":"2026-09-19T03:00:10Z","startedAt":"2026-09-19T03:00:11Z","endedAt":"2026-09-19T03:20:00Z","outcome":"failed","reason":"turn-error","envId":"e","sessionName":"s","result":null,"judged":[]},` +
	`"failedRuns":2,"retryAt":null,"inError":false}`

// usedUp is a one-off in the error state: its `at` run and its three retries all failed.
const usedUp = `{"timerId":"5eeb","repo":"KubeCoderApp/KubeCoder","title":"Sweep","prompt":"Sweep it.",` +
	`"at":"2026-09-18T18:00:00Z","cron":null,"timezone":"Europe/Amsterdam","model":null,"reasoningEffort":null,` +
	`"createdAt":"2026-09-18T08:00:00Z","nextRunAt":null,"lastScheduledFor":"2026-09-18T21:30:00Z","running":null,` +
	`"lastSuccess":null,` +
	`"lastFailure":{"scheduledFor":"2026-09-18T21:30:00Z","startedAt":"2026-09-18T21:30:01Z","endedAt":"2026-09-18T22:00:01Z","outcome":"failed","reason":"timeout","envId":"e","sessionName":"s","result":null,"judged":[]},` +
	`"failedRuns":4,"retryAt":null,"inError":true}`

// fakeController is surface ①'s env-scoped timer family as an httptest server: it serves a fixed
// list, answers a create with created, and records every request it saw.
type fakeController struct {
	t       *testing.T
	list    string // the items, comma-joined
	created string
	status  int    // non-zero: answer every request with this problem status instead
	problem string // the problem document sent with status
	calls   []string
	body    map[string]any
}

func (f *fakeController) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.calls = append(f.calls, r.Method+" "+r.URL.EscapedPath())
	if got := r.Header.Get("Authorization"); got != "Bearer "+token {
		f.t.Errorf("Authorization = %q, want the self-action bearer", got)
	}
	if f.status != 0 {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(f.status)
		_, _ = w.Write([]byte(f.problem))
		return
	}
	switch r.Method {
	case http.MethodGet:
		_, _ = w.Write([]byte(`{"items":[` + f.list + `]}`))
	case http.MethodPost:
		if err := json.NewDecoder(r.Body).Decode(&f.body); err != nil {
			f.t.Fatalf("decode create body: %v", err)
		}
		_, _ = w.Write([]byte(f.created))
	case http.MethodDelete:
		w.WriteHeader(http.StatusNoContent)
	}
}

// deps wires the verbs to f through the real outbound client, exactly as NewDeps would.
func deps(t *testing.T, f *fakeController, stdin string) (Deps, *bytes.Buffer, *bytes.Buffer) {
	t.Helper()
	f.t = t
	srv := httptest.NewServer(f)
	t.Cleanup(srv.Close)
	var out, errb bytes.Buffer
	return Deps{
		EnvId:  envID,
		Client: controllerclient.New(srv.URL, token),
		Out:    &out,
		Err:    &errb,
		Stdin:  strings.NewReader(stdin),
	}, &out, &errb
}

func promptFile(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "prompt.md")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// The prompt comes from --prompt-file, whole and verbatim — a multi-line prompt included — and the
// create reaches this env's own route naming no repo, then prints the timer it made.
func TestCreateReadsThePromptFile(t *testing.T) {
	f := &fakeController{created: cronTimer}
	d, out, errb := deps(t, f, "")

	const prompt = "Triage the inbox.\n\nThen report what moved.\n"
	code := Create(d, CreateArgs{Title: "Nightly triage", Cron: "0 3 * * *", ReasoningEffort: "high", PromptFile: promptFile(t, prompt)})
	if code != 0 {
		t.Fatalf("exit = %d, want 0; stderr:\n%s", code, errb)
	}
	if len(f.calls) != 1 || f.calls[0] != "POST /environments/"+envID+"/timers" {
		t.Fatalf("calls = %v, want one POST to this env's timers", f.calls)
	}
	want := map[string]any{"title": "Nightly triage", "prompt": prompt, "cron": "0 3 * * *", "reasoningEffort": "high"}
	if len(f.body) != len(want) {
		t.Errorf("body = %v, want exactly %v (no repo, no empty optional)", f.body, want)
	}
	for k, v := range want {
		if f.body[k] != v {
			t.Errorf("body[%q] = %q, want %q", k, f.body[k], v)
		}
	}
	wantOut := "timer 3f9a1c2e created: Nightly triage\n" +
		"schedule: cron 0 3 * * *\n" +
		"next run: 2026-09-20 03:00 +02:00\n"
	if out.String() != wantOut {
		t.Errorf("stdout:\n%s\nwant:\n%s", out, wantOut)
	}
}

// `--prompt-file -` reads the prompt from stdin, and a one-off passes its `at` through.
func TestCreateReadsThePromptFromStdin(t *testing.T) {
	f := &fakeController{created: oneOff}
	d, out, _ := deps(t, f, "Draft the release notes.\n")

	if code := Create(d, CreateArgs{Title: "Release notes", At: "2026-09-19T09:30:00+02:00", PromptFile: "-"}); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if f.body["prompt"] != "Draft the release notes.\n" || f.body["at"] != "2026-09-19T09:30:00+02:00" {
		t.Errorf("body = %v", f.body)
	}
	if _, ok := f.body["cron"]; ok {
		t.Errorf("body carries cron for a one-off: %v", f.body)
	}
	for _, want := range []string{"schedule: at 2026-09-19 09:30 +02:00", "next run: -"} {
		if !strings.Contains(out.String(), want) {
			t.Errorf("stdout missing %q:\n%s", want, out)
		}
	}
}

// A prompt file that cannot be read is exit 1 naming the cause, and nothing is dialed.
func TestCreateUnreadablePromptDialsNothing(t *testing.T) {
	f := &fakeController{created: cronTimer}
	d, out, errb := deps(t, f, "")

	code := Create(d, CreateArgs{Title: "t", Cron: "* * * * *", PromptFile: filepath.Join(t.TempDir(), "absent.md")})
	if code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if len(f.calls) != 0 {
		t.Errorf("dialed %v for an unreadable prompt", f.calls)
	}
	if !strings.Contains(errb.String(), "cannot read the prompt") || !strings.Contains(errb.String(), "absent.md") {
		t.Errorf("stderr = %q, want the cause naming the file", errb)
	}
	if out.Len() != 0 {
		t.Errorf("stdout = %q, want nothing", out)
	}
}

// The controller's refusal of a create — a 422 from its rules — is exit 3 carrying its title and
// detail, as a refused restart carries its composition error.
func TestCreateRefusalIsExitThreeWithTheControllersWords(t *testing.T) {
	f := &fakeController{status: http.StatusUnprocessableEntity,
		problem: `{"type":"validation-error","status":422,"title":"the timer is invalid","detail":"cron: 'every day' is not five fields"}`}
	d, out, errb := deps(t, f, "p")

	if code := Create(d, CreateArgs{Title: "t", Cron: "every day", PromptFile: "-"}); code != 3 {
		t.Fatalf("exit = %d, want 3", code)
	}
	want := "timer create refused: the timer is invalid\ncron: 'every day' is not five fields\n"
	if errb.String() != want {
		t.Errorf("stderr = %q, want %q", errb, want)
	}
	if out.Len() != 0 {
		t.Errorf("stdout = %q, want nothing on a refusal", out)
	}
}

// A time without an offset is refused by the request model itself, not by the timer's rules: the
// answer's title is generic and its reason sits only in the `errors` list, which the refusal prints.
func TestCreateRefusalByTheRequestModelNamesTheField(t *testing.T) {
	f := &fakeController{status: http.StatusUnprocessableEntity,
		problem: `{"type":"validation-error","status":422,"title":"request validation failed",` +
			`"errors":[{"loc":["body","at"],"msg":"Input should have timezone info","type":"timezone_aware"}]}`}
	d, _, errb := deps(t, f, "p")

	if code := Create(d, CreateArgs{Title: "t", At: "2027-03-01T09:00:00", PromptFile: "-"}); code != 3 {
		t.Fatalf("exit = %d, want 3", code)
	}
	want := "timer create refused: request validation failed\nat: Input should have timezone info\n"
	if errb.String() != want {
		t.Errorf("stderr = %q, want %q", errb, want)
	}
}

// The table: the id delete takes, the schedule, the next run and the split last record — success and
// skip/failure apart — then the title. Every time reads in the timer's own zone with its offset, and
// an instant that does not exist is `-`.
func TestListRendersTheTable(t *testing.T) {
	f := &fakeController{list: cronTimer + "," + oneOff + "," + neverRun}
	d, out, errb := deps(t, f, "")

	if code := List(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0; stderr:\n%s", code, errb)
	}
	if len(f.calls) != 1 || f.calls[0] != "GET /environments/"+envID+"/timers" {
		t.Fatalf("calls = %v, want one GET of this env's timers", f.calls)
	}
	want := "" +
		"ID        Schedule                    Next                     Last success             Last failure                              Title\n" +
		"3f9a1c2e  cron 0 3 * * *              2026-09-20 03:00 +02:00  2026-09-18 03:00 +02:00  2026-09-19 03:00 +02:00 skipped (in-use)  Nightly triage\n" +
		"77b0      at 2026-09-19 09:30 +02:00  -                        -                        2026-09-19 09:30 +02:00 failed (timeout)  Release notes\n" +
		"c0ffee    cron 30 9 * * 1             2026-09-21 09:30 +02:00  -                        -                                         Weekly deps\n"
	if out.String() != want {
		t.Errorf("table:\n%s\nwant:\n%s", out, want)
	}
}

// A one-off's retries show under Next: a pending retry by its number and due time, in the timer's
// zone; the error state as `in error`; a retry in flight as no next run. A cron timer beside them
// reads as it always did.
func TestListShowsAOneOffsRetriesAndErrorState(t *testing.T) { // 255 V09
	f := &fakeController{list: retryPending + "," + retryInFlight + "," + usedUp + "," + neverRun}
	d, out, errb := deps(t, f, "")

	if code := List(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0; stderr:\n%s", code, errb)
	}
	want := "" +
		"ID      Schedule                    Next                                Last success  Last failure                                      Title\n" +
		"d16e    at 2026-09-19 09:00 +02:00  retry 1 at 2026-09-19 10:00 +02:00  -             2026-09-19 09:00 +02:00 skipped (no-environment)  Digest\n" +
		"9a7e    at 2026-09-19 04:00 +02:00  -                                   -             2026-09-19 05:00 +02:00 failed (turn-error)       Purge\n" +
		"5eeb    at 2026-09-18 20:00 +02:00  in error                            -             2026-09-18 23:30 +02:00 failed (timeout)          Sweep\n" +
		"c0ffee  cron 30 9 * * 1             2026-09-21 09:30 +02:00             -             -                                                 Weekly deps\n"
	if out.String() != want {
		t.Errorf("table:\n%s\nwant:\n%s", out, want)
	}
}

// A retry is read from `retryAt`, with the count `failedRuns` gives.
func TestListNamesTheRetryByItsOwnTimeAndCount(t *testing.T) { // 255 V09
	third := strings.NewReplacer(
		`"failedRuns":1`, `"failedRuns":3`,
		`"retryAt":"2026-09-19T08:00:05Z"`, `"retryAt":"2026-09-19T11:41:00Z"`,
	).Replace(retryPending)
	d, out, _ := deps(t, &fakeController{list: third}, "")

	if code := List(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "  retry 3 at 2026-09-19 13:41 +02:00  ") {
		t.Errorf("table does not name the third retry by its retryAt:\n%s", out)
	}
}

// A timer in UTC renders with its +00:00 offset; the zone is each timer's own, not the pod's.
func TestListReadsEachTimerInItsOwnZone(t *testing.T) {
	utc := strings.Replace(neverRun, `"timezone":"Europe/Amsterdam"`, `"timezone":"UTC"`, 1)
	f := &fakeController{list: utc}
	d, out, _ := deps(t, f, "")

	if code := List(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "2026-09-21 07:30 +00:00") {
		t.Errorf("table does not read the UTC timer in UTC:\n%s", out)
	}
}

// An empty project says so in the table form.
func TestListEmpty(t *testing.T) {
	d, out, _ := deps(t, &fakeController{}, "")
	if code := List(d, false); code != 0 || out.String() != "no timers\n" {
		t.Errorf("exit %d, stdout %q; want 0 and \"no timers\"", code, out)
	}
}

// --output=json answers each timer whole, exactly as the controller sent it — the prompt and every
// field the render subset does not read included — and an empty project is `[]`.
func TestListJSONAnswersEachTimerWhole(t *testing.T) {
	f := &fakeController{list: cronTimer + "," + oneOff + "," + retryPending + "," + usedUp}
	d, out, _ := deps(t, f, "")

	if code := List(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	var got []map[string]any
	if err := json.Unmarshal(out.Bytes(), &got); err != nil {
		t.Fatalf("stdout is not a JSON array: %v\n%s", err, out)
	}
	var want []map[string]any
	if err := json.Unmarshal([]byte("["+cronTimer+","+oneOff+","+retryPending+","+usedUp+"]"), &want); err != nil {
		t.Fatal(err)
	}
	gotJSON, _ := json.Marshal(got)
	wantJSON, _ := json.Marshal(want)
	if string(gotJSON) != string(wantJSON) {
		t.Errorf("JSON is not the controller's timers whole:\n%s\nwant:\n%s", gotJSON, wantJSON)
	}
	if got[0]["prompt"] != "Triage the inbox." {
		t.Errorf("prompt = %v, want it carried", got[0]["prompt"])
	}
	if got[2]["failedRuns"] != float64(1) || got[2]["retryAt"] != "2026-09-19T08:00:05Z" || got[3]["inError"] != true {
		t.Errorf("retry state = %v / %v, want it carried", got[2], got[3])
	}

	d, out, _ = deps(t, &fakeController{}, "")
	if code := List(d, true); code != 0 || strings.TrimSpace(out.String()) != "[]" {
		t.Errorf("empty list: exit %d, stdout %q; want 0 and []", code, out)
	}
}

// Delete reaches this env's own timer route with the id and says so.
func TestDelete(t *testing.T) {
	f := &fakeController{}
	d, out, _ := deps(t, f, "")

	if code := Delete(d, "3f9a1c2e"); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(f.calls) != 1 || f.calls[0] != "DELETE /environments/"+envID+"/timers/3f9a1c2e" {
		t.Errorf("calls = %v", f.calls)
	}
	if out.String() != "timer 3f9a1c2e deleted\n" {
		t.Errorf("stdout = %q", out)
	}
}

// An id that is not this project's — unknown, or another project's — is the controller's 404: exit 1
// in the controller's own words, the lifecycle verbs' other-status arm.
func TestDeleteOfAnotherProjectsTimerIsTheControllers404(t *testing.T) {
	f := &fakeController{status: http.StatusNotFound,
		problem: `{"type":"not-found","status":404,"title":"no such timer","detail":"timer 'aa11' is not one of this project's"}`}
	d, out, errb := deps(t, f, "")

	if code := Delete(d, "aa11"); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if want := "timer delete failed: no such timer\ntimer 'aa11' is not one of this project's\n"; errb.String() != want {
		t.Errorf("stderr = %q, want %q", errb, want)
	}
	if out.Len() != 0 {
		t.Errorf("stdout = %q, want nothing", out)
	}
}

// The shared exit map, witnessed at each verb: a 403 is 4, a document-less 503 and a refused dial are
// 5, an unreadable timer store's 409 is 3.
func TestExitCodesAreTheLifecycleVerbs(t *testing.T) {
	verbs := map[string]func(Deps) int{
		"create": func(d Deps) int { return Create(d, CreateArgs{Title: "t", Cron: "* * * * *", PromptFile: "-"}) },
		"list":   func(d Deps) int { return List(d, false) },
		"delete": func(d Deps) int { return Delete(d, "x") },
	}
	cases := []struct {
		name       string
		status     int
		body       string
		wantCode   int
		wantStderr string
	}{
		{"forbidden", http.StatusForbidden, `{"type":"forbidden","status":403,"title":"t"}`, 4, "forbidden"},
		{"store unreadable", http.StatusConflict, `{"type":"conflict","status":409,"title":"the timer store is unreadable"}`, 3, "refused: the timer store is unreadable"},
	}
	for verb, run := range verbs {
		for _, tc := range cases {
			t.Run(verb+" "+tc.name, func(t *testing.T) {
				d, _, errb := deps(t, &fakeController{status: tc.status, problem: tc.body}, "p")
				if code := run(d); code != tc.wantCode {
					t.Fatalf("exit = %d, want %d", code, tc.wantCode)
				}
				if !strings.Contains(errb.String(), "timer "+verb) || !strings.Contains(errb.String(), tc.wantStderr) {
					t.Errorf("stderr = %q, want the verb and %q", errb, tc.wantStderr)
				}
			})
		}
		t.Run(verb+" bare 503", func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusServiceUnavailable)
			}))
			t.Cleanup(srv.Close)
			var errb bytes.Buffer
			d := Deps{EnvId: envID, Client: controllerclient.New(srv.URL, token), Out: io.Discard, Err: &errb, Stdin: strings.NewReader("p")}
			if code := run(d); code != 5 {
				t.Fatalf("exit = %d, want 5", code)
			}
			if !strings.Contains(errb.String(), "controller unreachable") {
				t.Errorf("stderr = %q", errb.String())
			}
		})
		t.Run(verb+" transport", func(t *testing.T) {
			srv := httptest.NewServer(http.NotFoundHandler())
			url := srv.URL
			srv.Close()
			d := Deps{EnvId: envID, Client: controllerclient.New(url, token), Out: io.Discard, Err: io.Discard, Stdin: strings.NewReader("p")}
			if code := run(d); code != 5 {
				t.Fatalf("exit = %d, want 5", code)
			}
		})
	}
}

// A missing precondition is exit 1 with the message, before any prompt is read or anything dialed —
// the client is nil on that path.
func TestPreconditionFailureDialsNothing(t *testing.T) {
	stdin := strings.NewReader("unread")
	var out, errb bytes.Buffer
	d := Deps{Out: &out, Err: &errb, Stdin: stdin, LoadErr: "kc timer is not configured for this pod: KUBECODER_ENV_TOKEN unset (broken or outdated pod)"}

	for name, run := range map[string]func() int{
		"create": func() int { return Create(d, CreateArgs{Title: "t", Cron: "* * * * *", PromptFile: "-"}) },
		"list":   func() int { return List(d, true) },
		"delete": func() int { return Delete(d, "x") },
	} {
		errb.Reset()
		if code := run(); code != 1 {
			t.Errorf("%s exit = %d, want 1", name, code)
		}
		if !strings.Contains(errb.String(), "KUBECODER_ENV_TOKEN unset") {
			t.Errorf("%s stderr = %q", name, errb.String())
		}
	}
	if stdin.Len() != len("unread") {
		t.Error("create read the prompt before the precondition failed")
	}
	if out.Len() != 0 {
		t.Errorf("stdout = %q, want nothing", out.String())
	}
}

// The precondition message names every missing piece and never the token's value.
func TestPreconditionErrorNamesWhatIsMissing(t *testing.T) {
	cfg := &config.Config{ControllerURL: "http://controller"}
	msg := preconditionError(cfg)
	for _, want := range []string{"kc timer is not configured", "env-id", "KUBECODER_ENV_TOKEN"} {
		if !strings.Contains(msg, want) {
			t.Errorf("message %q missing %q", msg, want)
		}
	}
	if strings.Contains(msg, "KUBECODER_CONTROLLER_URL") {
		t.Errorf("message %q names a piece that is set", msg)
	}

	cfg.Env.EnvId = envID
	cfg.SelfActionToken = token
	if msg := preconditionError(cfg); msg != "" {
		t.Errorf("fully configured pod reported %q", msg)
	}
}
