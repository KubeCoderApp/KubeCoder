package session

import (
	"bytes"
	"os"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

func boolPtr(b bool) *bool { return &b }

// assertWasWorking checks the PERSISTED row's restore-nudge verdict: that it was recorded at all
// (absent is a distinct value — no evidence — that a capture point covering the row must never
// leave), and that it reads as want.
func assertWasWorking(t *testing.T, name string, want bool) {
	t.Helper()
	for _, s := range ReadRegistry().Sessions {
		if s.Name != name {
			continue
		}
		if s.WasWorking == nil {
			t.Fatalf("row %q carries no wasWorking verdict; want %v", name, want)
		}
		if *s.WasWorking != want {
			t.Errorf("row %q wasWorking = %v, want %v", name, *s.WasWorking, want)
		}
		return
	}
	t.Fatalf("no row named %q in the registry", name)
}

// The SIGTERM flip is the authoritative capture: `claude` is still alive, so every row it flips to
// was-running is stamped with what its own status file says right now.
func TestFlipCapturesWasWorkingEvidence(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-1","status":"busy"}`)
	writeStatusFile(t, dir, "12.json", `{"sessionId":"sess-2","status":"shell"}`)
	writeStatusFile(t, dir, "13.json", `{"sessionId":"sess-3","status":"idle"}`)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-2", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-3", SessionId: "sess-3", Status: contracts.SessionRegistryStatusRunning},
	}})

	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	assertWasWorking(t, "claude", true)
	assertWasWorking(t, "claude-2", true)
	assertWasWorking(t, "claude-3", false)
}

// Each capture point writes a FRESH verdict for the rows it covers, so a claim from an earlier pod
// lifetime is never left standing — including when the evidence has gone missing entirely.
func TestFlipOverwritesStaleEvidence(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	useClaudeHome(t, cfg) // an EMPTY status directory: no evidence for either row
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Status: contracts.SessionRegistryStatusRunning, WasWorking: boolPtr(true)},
		{Name: "claude-2", SessionId: "", Status: contracts.SessionRegistryStatusRunning, WasWorking: boolPtr(true)},
	}})

	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	assertWasWorking(t, "claude", false)
	assertWasWorking(t, "claude-2", false)
}

// Boot inference covers the CRASH path — the rows still persisted running, where no flip ran — and
// never overwrites the verdict a flip already recorded on a was-running row. The restore CONSUMES
// each verdict as it goes, so the nudge it delivered is what the capture is read back through.
func TestRestoreCapturesCrashPathEvidenceOnly(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-1","status":"busy"}`)
	writeStatusFile(t, dir, "12.json", `{"sessionId":"sess-2","status":"idle"}`)
	writeStatusFile(t, dir, "13.json", `{"sessionId":"sess-3","status":"idle"}`)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-2", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning},
		// A was-running row: the flip already ruled it working while claude was alive, and its now
		// stale status file must not talk it back down.
		{Name: "claude-3", SessionId: "sess-3", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	assertNudged(t, l, "claude", NudgeInterrupted)
	assertNudged(t, l, "claude-2", NudgeNone)
	assertNudged(t, l, "claude-3", NudgeInterrupted)
}

// The boot read is ONE snapshot taken before the first relaunch: a relaunched `claude` can overwrite
// the status file of a session queued behind it, so a per-row read could find that evidence gone.
func TestRestoreSnapshotsStatusDirBeforeFirstRelaunch(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-1","status":"busy"}`)
	writeStatusFile(t, dir, "12.json", `{"sessionId":"sess-2","status":"busy"}`)
	// Restoring the FIRST session wipes the directory: the worst case of a relaunch overwriting the
	// leftovers.
	l.beforeLaunch["claude"] = func() {
		if err := os.RemoveAll(dir); err != nil {
			t.Errorf("wipe: %v", err)
		}
	}
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-2", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	assertNudged(t, l, "claude", NudgeInterrupted)
	assertNudged(t, l, "claude-2", NudgeInterrupted)
}

// A registry left by the PRE-RENAME worker carries `interrupted` where the row now carries
// `wasWorking` — the whole reason slice 149's rename shipped no compatibility shim. The row must
// survive the unknown key (ReadRegistry swallows a decode error into an EMPTY registry, so a
// tightened decode would lose every session silently), restore without a nudge because the stale key
// is not evidence, and come back rewritten without it.
func TestRestoreToleratesPreRenameInterruptedKey(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRawRegistry(t, `{
  "sessions": [
    {
      "name": "claude",
      "sessionId": "sess-1",
      "cwd": "/work/p",
      "lastActivityAt": "2026-06-16T18:40:11Z",
      "status": "was-running",
      "interrupted": true
    }
  ]
}
`)

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}

	call := lastLaunch(t, l, "claude")
	if call.sessionID != "sess-1" {
		t.Errorf("restored sessionID = %q, want sess-1 (the row must survive the unknown key)", call.sessionID)
	}
	if call.nudge != NudgeNone {
		t.Error("the pre-rename key is not evidence; the session must resume bare")
	}
	if got := ReadRegistry().Sessions; len(got) != 1 || got[0].Name != "claude" || got[0].Status != contracts.SessionRegistryStatusRunning {
		t.Fatalf("registry = %+v, want the one restored row running", got)
	}

	data, err := os.ReadFile(RegistryPath())
	if err != nil {
		t.Fatalf("read registry: %v", err)
	}
	if bytes.Contains(data, []byte("interrupted")) {
		t.Errorf("the rewritten row still carries the pre-rename key:\n%s", data)
	}
}

// Every miss is logged loudly enough that the silence is visible: a row the snapshot cannot answer
// for is stamped not-working AND says so.
func TestCaptureLogsEveryMiss(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	useClaudeHome(t, cfg)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-gone", Status: contracts.SessionRegistryStatusRunning},
	}})

	h := captureLogs(t)
	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	found := false
	for _, r := range h.warnings() {
		if r.Message == "no usable Claude status for session; recording it as not working" {
			found = true
		}
	}
	if !found {
		t.Error("a row with no usable status must be logged loudly")
	}
}
