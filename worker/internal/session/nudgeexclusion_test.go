package session

import (
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// The instants the exclusion tests tell apart: the session's newest message before its pod went down,
// the restore nudge's prompt and the reply to it, and a later turn of the session's own. A test that
// reads back the wrong one cannot pass by coincidence.
var (
	priorUseTs = time.Date(2026, 10, 9, 8, 0, 0, 0, time.UTC)
	nudgeTs    = time.Date(2026, 10, 9, 9, 0, 0, 0, time.UTC)
	nudgeReply = nudgeTs.Add(time.Minute)
	ownTurnTs  = time.Date(2026, 10, 9, 11, 0, 0, 0, time.UTC)
	ownReply   = ownTurnTs.Add(time.Minute)
)

// userRecord renders a user record as Claude writes one: content is the raw JSON of message.content,
// extra any further top-level fields ("" for none).
func userRecord(ts time.Time, content, extra string) string {
	return `{"type":"user",` + extra + `"timestamp":"` + ts.UTC().Format("2006-01-02T15:04:05.000Z") +
		`","message":{"role":"user","content":` + content + `}}` + "\n"
}

// promptRecord renders a typed prompt: a user record whose content is the prompt string.
func promptRecord(ts time.Time, text string) string {
	return userRecord(ts, mustJSONString(text), "")
}

// queuedPromptRecord renders a prompt Claude was given while a turn ran: an attachment record it injects
// into the running turn, with no user record of its own. mode is its commandMode, origin the raw JSON of
// its origin ("" for none, as older versions write it).
func queuedPromptRecord(ts time.Time, prompt, mode, origin string) string {
	attachment := `{"type":"queued_command","prompt":` + mustJSONString(prompt) + `,"commandMode":"` + mode + `"`
	if origin != "" {
		attachment += `,"origin":` + origin
	}
	return `{"type":"attachment","attachment":` + attachment + `},"timestamp":"` + ts.UTC().Format("2006-01-02T15:04:05.000Z") + `"}` + "\n"
}

// The transcripts a nudged session goes through: its own work up to the pod's death, then the
// restore nudge and its reply, then a turn of its own.
var (
	priorTranscript   = promptRecord(priorUseTs.Add(-time.Hour), "run the suite in the background") + messageRecord(priorUseTs, "started it")
	nudgedTranscript  = priorTranscript + promptRecord(nudgeTs, restoreNudge) + messageRecord(nudgeReply, "carrying on")
	ownTurnTranscript = nudgedTranscript + promptRecord(ownTurnTs, "now write the docs") + messageRecord(ownReply, "done")
)

// newExclusionManager builds a manager whose Claude status directory and transcripts live under one
// temporary home, and returns that home and the status directory.
func newExclusionManager(t *testing.T) (*Manager, *fakeLauncher, string, string) {
	t.Helper()
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	dir := useClaudeHome(t, cfg)
	m.activity = newTranscriptActivity(cfg)
	return m, l, cfg.Home, dir
}

// rowNamed returns the persisted registry row of that name.
func rowNamed(t *testing.T, name string) contracts.SessionEntry {
	t.Helper()
	for _, s := range ReadRegistry().Sessions {
		if s.Name == name {
			return s
		}
	}
	t.Fatalf("no row named %q in the registry", name)
	return contracts.SessionEntry{}
}

func timePtr(t time.Time) *time.Time { return &t }

// assertExclusion checks the persisted row's exclusion: none when want is false, else present with the
// prior use wantAt (nil: none recorded).
func assertExclusion(t *testing.T, name string, want bool, wantAt *time.Time) {
	t.Helper()
	got := rowNamed(t, name).NudgeExclusion
	switch {
	case !want && got != nil:
		t.Errorf("row %q carries nudgeExclusion %+v, want none", name, got)
	case want && got == nil:
		t.Errorf("row %q carries no nudgeExclusion, want one", name)
	case want && wantAt == nil && got.LastUsedAt != nil:
		t.Errorf("row %q nudgeExclusion.lastUsedAt = %v, want none recorded", name, *got.LastUsedAt)
	case want && wantAt != nil && (got.LastUsedAt == nil || !got.LastUsedAt.Equal(*wantAt)):
		t.Errorf("row %q nudgeExclusion.lastUsedAt = %v, want %v", name, got.LastUsedAt, *wantAt)
	}
}

// Both capture points qualify a working verdict with whether the turn had ended leaving a background
// shell (`shell`) or was still in flight (`busy`); a session not working carries no qualifier. The
// crash path's capture is persisted as the flip's is.
func TestCapturePointsQualifyWasWorkingWithTheShell(t *testing.T) {
	statuses := map[string]string{"claude": "busy", "claude-2": "shell", "claude-3": "idle", "claude-4": "waiting"}
	want := map[string]struct {
		working bool
		shell   *bool
	}{
		"claude":   {true, boolPtr(false)},
		"claude-2": {true, boolPtr(true)},
		"claude-3": {false, nil},
		"claude-4": {false, nil},
	}
	for _, capture := range []struct {
		name string
		run  func(*Manager) error
	}{
		{"sigterm-flip", func(m *Manager) error { return m.FlipRunningToWasRunning() }},
		{"crash-path", func(m *Manager) error { _, _, err := m.beginRestore(); return err }},
	} {
		t.Run(capture.name, func(t *testing.T) {
			m, _, _, dir := newExclusionManager(t)
			var rows []contracts.SessionEntry
			for name, status := range statuses {
				writeStatusFile(t, dir, name+".json", `{"sessionId":"sess-`+name+`","status":"`+status+`"}`)
				rows = append(rows, contracts.SessionEntry{Name: name, SessionId: "sess-" + name, Cwd: testAbsCwd, Status: contracts.SessionRegistryStatusRunning})
			}
			seedRegistry(t, contracts.RuntimeState{Sessions: rows})

			if err := capture.run(m); err != nil {
				t.Fatalf("capture: %v", err)
			}
			for name, w := range want {
				row := rowNamed(t, name)
				if row.WasWorking == nil || *row.WasWorking != w.working {
					t.Errorf("row %q wasWorking = %v, want %v", name, row.WasWorking, w.working)
				}
				switch {
				case w.shell == nil && row.WasWorkingShell != nil:
					t.Errorf("row %q wasWorkingShell = %v, want absent", name, *row.WasWorkingShell)
				case w.shell != nil && (row.WasWorkingShell == nil || *row.WasWorkingShell != *w.shell):
					t.Errorf("row %q wasWorkingShell = %v, want %v", name, row.WasWorkingShell, *w.shell)
				}
			}
		})
	}
}

// A shell nudge resumes the session with the same interrupted wording as a mid-turn one, consumes the
// evidence, and starts an exclusion recording the session's newest message before the nudge.
func TestShellNudgeStartsAnExclusionRecordingThePriorUse(t *testing.T) {
	m, l, home, _ := newExclusionManager(t)
	writeTranscriptAt(t, home, testAbsCwd, "sess-a", priorTranscript)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, Status: contracts.SessionRegistryStatusWasRunning,
			WasWorking: boolPtr(true), WasWorkingShell: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	assertNudged(t, l, "claude", NudgeInterrupted)
	row := rowNamed(t, "claude")
	if row.WasWorking != nil || row.WasWorkingShell != nil {
		t.Errorf("row keeps its evidence (wasWorking %v, wasWorkingShell %v); the restore consumes both", row.WasWorking, row.WasWorkingShell)
	}
	assertExclusion(t, "claude", true, timePtr(priorUseTs))
}

// A shell nudge whose transcript resolves no message still starts an exclusion: it records no prior
// use, and the session contributes none.
func TestShellNudgeWithNoTranscriptRecordsNoPriorUse(t *testing.T) {
	m, _, _, _ := newExclusionManager(t)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, Status: contracts.SessionRegistryStatusWasRunning,
			WasWorking: boolPtr(true), WasWorkingShell: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	assertExclusion(t, "claude", true, nil)
	if got := m.LastMessage(); !got.IsZero() {
		t.Errorf("LastMessage = %v, want zero", got)
	}
}

// Only a nudge known to be for a background shell is excluded. A mid-turn verdict, a working verdict
// an earlier worker recorded with no qualifier, no evidence, and a queued nudge (which outranks shell
// evidence) all start none.
func TestOnlyAShellNudgeStartsAnExclusion(t *testing.T) {
	for _, tc := range []struct {
		name      string
		entry     contracts.SessionEntry
		wantNudge Nudge
	}{
		{"mid-turn", contracts.SessionEntry{WasWorking: boolPtr(true), WasWorkingShell: boolPtr(false)}, NudgeInterrupted},
		{"previous-worker-verdict", contracts.SessionEntry{WasWorking: boolPtr(true)}, NudgeInterrupted},
		{"not-working", contracts.SessionEntry{WasWorking: boolPtr(false)}, NudgeNone},
		{"queued-over-shell", contracts.SessionEntry{WasWorking: boolPtr(true), WasWorkingShell: boolPtr(true), NudgeQueued: boolPtr(true)}, NudgeQueued},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, l, home, _ := newExclusionManager(t)
			writeTranscriptAt(t, home, testAbsCwd, "sess-a", priorTranscript)
			row := tc.entry
			row.Name, row.SessionId, row.Cwd, row.Status = "claude", "sess-a", testAbsCwd, contracts.SessionRegistryStatusWasRunning
			seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{row}})

			if err := m.RestoreAll(); err != nil {
				t.Fatalf("RestoreAll: %v", err)
			}
			assertNudged(t, l, "claude", tc.wantNudge)
			assertExclusion(t, "claude", false, nil)
		})
	}
}

// A restore that finds the session already alive launches nothing, so shell evidence on its row starts
// no exclusion: there is no nudge to exclude.
func TestSkipIfAliveRestoreStartsNoExclusion(t *testing.T) {
	m, l, home, _ := newExclusionManager(t)
	writeTranscriptAt(t, home, testAbsCwd, "sess-a", priorTranscript)
	l.setAlive("claude", true)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, Status: contracts.SessionRegistryStatusWasRunning,
			WasWorking: boolPtr(true), WasWorkingShell: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	if calls := l.calls(); len(calls) != 0 {
		t.Errorf("launches = %+v, want none (the session was already alive)", calls)
	}
	assertExclusion(t, "claude", false, nil)
}

// A registry row an earlier worker wrote, carrying neither new field, restores as it did: its
// was-working verdict reads as a turn in flight, so its nudge counts.
func TestPreviousWorkerRowRestoresAsAMidTurnNudge(t *testing.T) {
	m, l, _, _ := newExclusionManager(t)
	seedRawRegistry(t, `{
  "sessions": [
    {
      "name": "claude",
      "sessionId": "sess-a",
      "cwd": "/work/proj",
      "lastActivityAt": "2026-10-08T18:40:11Z",
      "status": "was-running",
      "wasWorking": true
    }
  ]
}
`)

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	assertNudged(t, l, "claude", NudgeInterrupted)
	assertExclusion(t, "claude", false, nil)
}

// The exclusion rests on the registry row, so a later pod's restore before the session's next turn of
// its own carries it on whatever that restore does, the nudge's reply being the newest message by
// then: no nudge, a nudge resuming the excluded turn, and another shell nudge all keep it with its
// first prior use. A queued nudge counts and drops it. Once the transcript holds a turn of the
// session's own, every restore ends it, and a shell nudge then starts a fresh one from the newest
// message.
func TestExclusionOutlivesItsPodUntilATurnOfItsOwn(t *testing.T) {
	for _, tc := range []struct {
		name       string
		transcript string
		evidence   contracts.SessionEntry
		wantNudge  Nudge
		want       bool
		wantAt     *time.Time
	}{
		{"idle", nudgedTranscript, contracts.SessionEntry{WasWorking: boolPtr(false)}, NudgeNone, true, timePtr(priorUseTs)},
		{"resumes-excluded-turn", nudgedTranscript, contracts.SessionEntry{WasWorking: boolPtr(true), WasWorkingShell: boolPtr(false)}, NudgeInterrupted, true, timePtr(priorUseTs)},
		{"shell-again", nudgedTranscript, contracts.SessionEntry{WasWorking: boolPtr(true), WasWorkingShell: boolPtr(true)}, NudgeInterrupted, true, timePtr(priorUseTs)},
		{"queued", nudgedTranscript, contracts.SessionEntry{WasWorking: boolPtr(false), NudgeQueued: boolPtr(true)}, NudgeQueued, false, nil},
		{"own-turn-idle", ownTurnTranscript, contracts.SessionEntry{WasWorking: boolPtr(false)}, NudgeNone, false, nil},
		{"own-turn-mid-turn", ownTurnTranscript, contracts.SessionEntry{WasWorking: boolPtr(true), WasWorkingShell: boolPtr(false)}, NudgeInterrupted, false, nil},
		{"own-turn-shell", ownTurnTranscript, contracts.SessionEntry{WasWorking: boolPtr(true), WasWorkingShell: boolPtr(true)}, NudgeInterrupted, true, timePtr(ownReply)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, l, home, _ := newExclusionManager(t)
			writeTranscriptAt(t, home, testAbsCwd, "sess-a", tc.transcript)
			row := tc.evidence
			row.Name, row.SessionId, row.Cwd, row.Status = "claude", "sess-a", testAbsCwd, contracts.SessionRegistryStatusWasRunning
			row.NudgeExclusion = &contracts.NudgeExclusion{LastUsedAt: timePtr(priorUseTs)}
			seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{row}})

			if err := m.RestoreAll(); err != nil {
				t.Fatalf("RestoreAll: %v", err)
			}
			assertNudged(t, l, "claude", tc.wantNudge)
			assertExclusion(t, "claude", tc.want, tc.wantAt)
		})
	}
}

// excludedRunningRow seeds one running, live session carrying an exclusion with the given prior use,
// whose newest status file says busy.
func excludedRunningRow(t *testing.T, l *fakeLauncher, dir string, at *time.Time) {
	t.Helper()
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-a","status":"busy"}`)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, LastActivityAt: registryTs, Status: contracts.SessionRegistryStatusRunning,
			NudgeExclusion: &contracts.NudgeExclusion{LastUsedAt: at}},
	}})
	l.setAlive("claude", true)
}

// An excluded nudge's turn is never in flight, though its status reads busy. A prompt of the session's
// own puts it back in flight, and ends the exclusion on the row so it stays ended.
func TestExcludedTurnIsNotInFlightUntilATurnOfItsOwn(t *testing.T) {
	m, l, home, dir := newExclusionManager(t)
	excludedRunningRow(t, l, dir, timePtr(priorUseTs))
	writeTranscriptAt(t, home, testAbsCwd, "sess-a", nudgedTranscript)

	if m.TurnInFlight() {
		t.Fatal("TurnInFlight during an excluded nudge's turn = true, want false")
	}
	assertExclusion(t, "claude", true, timePtr(priorUseTs))

	writeTranscriptAt(t, home, testAbsCwd, "sess-a", nudgedTranscript+promptRecord(ownTurnTs, "now write the docs"))
	if !m.TurnInFlight() {
		t.Error("TurnInFlight once a turn of the session's own started = false, want true")
	}
	assertExclusion(t, "claude", false, nil)
}

// A prompt the operator types while the excluded nudge's turn runs is a turn of the session's own: the
// turn they now direct is in flight and its messages count, and the exclusion ends on the row.
func TestPromptTypedIntoAnExcludedTurnEndsTheExclusion(t *testing.T) {
	m, l, home, dir := newExclusionManager(t)
	excludedRunningRow(t, l, dir, timePtr(priorUseTs))
	writeTranscriptAt(t, home, testAbsCwd, "sess-a", nudgedTranscript+
		queuedPromptRecord(ownTurnTs, "stop that and write the docs instead", "prompt", `{"kind":"human"}`)+messageRecord(ownReply, "writing them"))

	if !m.TurnInFlight() {
		t.Error("TurnInFlight after the operator steered the turn = false, want true")
	}
	if got := m.LastMessage(); !got.Equal(ownReply) {
		t.Errorf("LastMessage after the operator steered the turn = %v, want %v", got, ownReply)
	}
	assertExclusion(t, "claude", false, nil)
}

// An excluded session answers LastMessage with the prior use its exclusion records, never the nudge's
// messages, and with nothing when it records none. Its own view's lastActivityAt (D164) is not
// narrowed. A turn of its own makes its newest message count again and ends the exclusion on the row.
func TestExcludedSessionAnswersLastMessageWithItsPriorUse(t *testing.T) {
	t.Run("prior-use", func(t *testing.T) {
		m, l, home, dir := newExclusionManager(t)
		excludedRunningRow(t, l, dir, timePtr(priorUseTs))
		writeTranscriptAt(t, home, testAbsCwd, "sess-a", nudgedTranscript)

		if got := m.LastMessage(); !got.Equal(priorUseTs) {
			t.Errorf("LastMessage = %v, want the prior use %v", got, priorUseTs)
		}
		if got := findView(t, m.List(), "claude").LastActivityAt; !got.Equal(nudgeReply) {
			t.Errorf("the session's own lastActivityAt = %v, want its newest message %v", got, nudgeReply)
		}

		writeTranscriptAt(t, home, testAbsCwd, "sess-a", ownTurnTranscript)
		if got := m.LastMessage(); !got.Equal(ownReply) {
			t.Errorf("LastMessage after a turn of its own = %v, want %v", got, ownReply)
		}
		assertExclusion(t, "claude", false, nil)
	})
	t.Run("no-prior-use", func(t *testing.T) {
		m, l, home, dir := newExclusionManager(t)
		excludedRunningRow(t, l, dir, nil)
		writeTranscriptAt(t, home, testAbsCwd, "sess-a", promptRecord(nudgeTs, restoreNudge)+messageRecord(nudgeReply, "carrying on"))

		if got := m.LastMessage(); !got.IsZero() {
			t.Errorf("LastMessage = %v, want zero", got)
		}
		assertExclusion(t, "claude", true, nil)
	})
}

// A turn of the session's own is a prompt it was given that is not the interrupted nudge: typed text,
// text blocks, a slash command, a `!` command, and the queued nudge, which only the session can have
// asked for; a prompt typed while a turn ran is read from its queued_command attachment on the same
// terms. The nudge itself, a tool result, a meta record, a task notification, an interruption marker,
// another session's message and a coordinator's note open none.
func TestOwnPrompt(t *testing.T) {
	for _, tc := range []struct {
		name   string
		record string
		want   bool
	}{
		{"typed", promptRecord(ownTurnTs, "now write the docs"), true},
		{"text-blocks", userRecord(ownTurnTs, `[{"type":"text","text":"now write the docs"}]`, ""), true},
		{"slash-command", promptRecord(ownTurnTs, "<command-message>run-slice</command-message>\n<command-name>/dev:run-slice</command-name>"), true},
		{"bash-input", promptRecord(ownTurnTs, "<bash-input>ls</bash-input>"), true},
		{"queued-nudge", promptRecord(ownTurnTs, queuedNudge), true},
		{"interrupted-nudge", promptRecord(ownTurnTs, restoreNudge), false},
		{"interrupted-nudge-as-block", userRecord(ownTurnTs, `[{"type":"text","text":`+mustJSONString(restoreNudge)+`}]`, ""), false},
		{"tool-result", userRecord(ownTurnTs, `[{"type":"tool_result","tool_use_id":"t1","content":"ok"}]`, ""), false},
		{"meta", userRecord(ownTurnTs, mustJSONString("Caveat: the messages below were generated by the user"), `"isMeta":true,`), false},
		{"task-notification", promptRecord(ownTurnTs, "<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>"), false},
		{"interruption", promptRecord(ownTurnTs, "[Request interrupted by user]"), false},
		{"assistant", messageRecord(ownTurnTs, "now write the docs"), false},
		{"typed-mid-turn", queuedPromptRecord(ownTurnTs, "now write the docs", "prompt", `{"kind":"human"}`), true},
		{"typed-mid-turn-no-origin", queuedPromptRecord(ownTurnTs, "now write the docs", "prompt", ""), true},
		{"interrupted-nudge-mid-turn", queuedPromptRecord(ownTurnTs, restoreNudge, "prompt", ""), false},
		{"task-notification-mid-turn", queuedPromptRecord(ownTurnTs, "<task-notification>\n<task-id>b1</task-id>\n</task-notification>", "task-notification", `{"kind":"task-notification"}`), false},
		{"peer-mid-turn", queuedPromptRecord(ownTurnTs, "<cross-session-message from-name=\"kubecoder\">\nhas a response\n</cross-session-message>", "prompt", `{"kind":"peer"}`), false},
		{"coordinator-mid-turn", `{"type":"attachment","attachment":{"type":"queued_command","prompt":"use the corrected spelling","origin":{"kind":"coordinator"},"isMeta":true},"timestamp":"2026-10-09T11:00:00.000Z"}` + "\n", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			home := t.TempDir()
			writeTranscriptAt(t, home, testAbsCwd, "sess-a", tc.record)
			if got := ownTurnSince(home, "sess-a", testAbsCwd, nil); got != tc.want {
				t.Errorf("ownTurnSince = %v, want %v", got, tc.want)
			}
		})
	}
}

// Only a prompt after the exclusion's prior use is a turn since it: the prompts the session had before
// the nudge are not, the last of them at the prior use itself included. With no prior use recorded,
// any prompt in the tail is.
func TestOwnTurnSinceCountsOnlyAfterThePriorUse(t *testing.T) {
	home := t.TempDir()
	writeTranscriptAt(t, home, testAbsCwd, "sess-a",
		promptRecord(priorUseTs.Add(-time.Hour), "earlier")+promptRecord(priorUseTs, "at the prior use")+messageRecord(priorUseTs, "ok")+
			promptRecord(nudgeTs, restoreNudge))
	if ownTurnSince(home, "sess-a", testAbsCwd, timePtr(priorUseTs)) {
		t.Error("ownTurnSince counted a prompt from before the nudge")
	}
	if !ownTurnSince(home, "sess-a", testAbsCwd, nil) {
		t.Error("ownTurnSince with no prior use did not count the prompts in the tail")
	}
	if !ownTurnSince(home, "sess-a", testAbsCwd, timePtr(priorUseTs.Add(-2*time.Hour))) {
		t.Error("ownTurnSince did not count a prompt after an earlier prior use")
	}
}

// The read path ends only the exclusion it read, on the conversation it read it from, and never under
// the shutdown mark: the SIGTERM flip stays the pod's last registry mutation.
func TestEndExclusionClearsOnlyWhatItRead(t *testing.T) {
	read := useTarget{name: "claude", sessionId: "sess-a", cwd: testAbsCwd,
		exclusion: &contracts.NudgeExclusion{LastUsedAt: timePtr(priorUseTs)}}
	for _, tc := range []struct {
		name     string
		row      contracts.NudgeExclusion
		session  string
		shutdown bool
		want     bool
	}{
		{"same", contracts.NudgeExclusion{LastUsedAt: timePtr(priorUseTs)}, "sess-a", false, false},
		{"another-exclusion", contracts.NudgeExclusion{LastUsedAt: timePtr(ownReply)}, "sess-a", false, true},
		{"no-prior-use", contracts.NudgeExclusion{}, "sess-a", false, true},
		{"another-conversation", contracts.NudgeExclusion{LastUsedAt: timePtr(priorUseTs)}, "sess-b", false, true},
		{"shutting-down", contracts.NudgeExclusion{LastUsedAt: timePtr(priorUseTs)}, "sess-a", true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, _, _, _ := newExclusionManager(t)
			exclusion := tc.row
			seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
				{Name: "claude", SessionId: tc.session, Cwd: testAbsCwd, Status: contracts.SessionRegistryStatusRunning, NudgeExclusion: &exclusion},
			}})
			m.shuttingDown = tc.shutdown

			m.endExclusion(read)
			if got := rowNamed(t, "claude").NudgeExclusion != nil; got != tc.want {
				t.Errorf("row keeps its exclusion = %v, want %v", got, tc.want)
			}
		})
	}
}

// WK-08: the restore reads the newest message a new exclusion records off the manager mutex. A
// derivation that re-enters the manager deadlocks if the restore still holds it.
func TestExclusionFactsReadOffTheManagerMutex(t *testing.T) {
	m, _, _, _ := newExclusionManager(t)
	m.activity = &reentrantActivity{m: m}
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, Status: contracts.SessionRegistryStatusWasRunning,
			WasWorking: boolPtr(true), WasWorkingShell: boolPtr(true)},
	}})

	done := make(chan error, 1)
	go func() { done <- m.RestoreAll() }()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("RestoreAll: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("the restore deadlocked — the exclusion's transcript reads must run OFF the manager mutex (WK-08)")
	}
	assertExclusion(t, "claude", true, timePtr(transcriptTs))
}
